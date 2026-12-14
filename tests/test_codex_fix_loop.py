"""Tests for cw.codex_fix_loop — the bounded codex fix-loop adapter (#1392)."""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from cw.auto_dev_result import OperatorConstraintsSource
from cw.blocked_result import make_blocked
from cw.codex_fix_loop import (
    _MAX_FIX_CYCLES,
    FIX_CYCLE_FLOOR_SECONDS,
    _build_fix_codex_argv,
    _build_fix_prompt,
    _commit_fix_cycle,
    _driver,
    commit,
    review_pass,
    run_review_with_fix_loop,
)
from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER
from cw.codex_fix_loop.convergence import _open_finding_key, _track_open_findings
from cw.codex_fix_loop.park import _ESCALATE_AT_CYCLE
from cw.codex_fix_loop.snapshot import _verdict_snapshot_filename
from cw.codex_review import (
    _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS,
    _MIN_ROLE_TIMEOUT_SECONDS,
    _REVIEWER_ROLE_AGENT_FILES,
    CODEX_BUDGET_EXHAUSTED,
    CODEX_FIX_CONSTRAINT_VIOLATION,
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_GROWTH_BUDGET,
    CODEX_FIX_REVERTED_BRANCH,
    CODEX_FIX_SCOPE_DRIFT,
    CODEX_FIX_SCOPE_VIOLATION,
    CODEX_MODEL_CAPACITY,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_MUST_FIX_MECHANICALLY_REJECTED,
    CODEX_REVIEW_UNPARSEABLE,
    FIX_LOOP_DIVERGING,
    render_verdict_comment,
    run_review,
    synthesize_codex_review_result,
)
from cw.codex_review import _roles as codex_roles
from cw.codex_review import core as codex_review_core
from cw.codex_review._capability import _PROBE_ARGV
from cw.codex_review._engine_round import EngineRoundSpec
from cw.codex_runner import CodexRunResult
from cw.codex_usage import UsageAccumulator
from cw.events import read_events
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import SandboxMode, Stage, TicketTask
from cw.models.enums import OrchestratorEventType
from cw.models.operator_constraint import OperatorConstraint
from cw.models.usage import UsageStage
from cw.review_engine.context import EngineContext
from cw.review_finding_dispositions import (
    FindingDisposition,
    _disposition_key,
    render_finding_disposition_block,
)
from cw.review_findings import (
    AcceptedFinding,
    ReviewVerdict,
    consolidate_verdict,
    has_held_findings,
    write_review_verdict,
)
from cw.stage_verification.growth import LoopGrowthBudget, RunGrowth
from tests import _git_sandbox
from tests._codex_review_helpers import (
    _Clock,
    _install_pre_commit_hook,
    _is_fix_argv,
    _measured_from_head,
    _observed_comments,
    _SequencedRunner,
    _serve_comments,
    _stage_merge_from_other_branch,
    _write,
    assert_clean_after_refusal,
    exclude_cw_dir,
    login_context,
)
from tests._review_convergence_helpers import codex_audit_fixture
from tests._shared.git_repos import add_bare_origin, commit_tracked_file, git_in
from tests._shared.review_builders import (
    _EVIDENCE_GAP,
    _make_constraint,
    _make_diff,
    _make_finding,
    _make_reviewer_doc,
)
from tests._shared.session_seeding import _make_ticket_task
from tests._tool_fakes import codex_usage_stdout
from tests.test_review_adjudication import _make_voided_finding

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_runner import CodexRunner
    from cw.review_findings import ReviewerFindingsDocument
    from tests._codex_review_helpers import ServedSnapshot

    _FixBehavior = CodexRunResult | Callable[[Path, list[str]], CodexRunResult] | None

# ---------------------------------------------------------------------------
# Fixtures / doubles
# ---------------------------------------------------------------------------

_CONTENT = "def broken():\n    return 1\n"


def _worktree(
    make_git_repo: Callable[..., Path],
    name: str,
    *,
    content: str = _CONTENT,
    manifest: dict[str, str] | None = None,
    feature_files: dict[str, str] | None = None,
) -> Path:
    repo = make_git_repo(name)
    exclude_cw_dir(repo)
    if manifest is not None:
        for rel_path, text in manifest.items():
            _write(repo / rel_path, text)
        git_in(repo, "add", *manifest.keys())
        git_in(repo, "commit", "-m", "add manifest")
    git_in(repo, "checkout", "-b", "feature")
    files = feature_files if feature_files is not None else {"new.py": content}
    for rel_path, text in files.items():
        _write(repo / rel_path, text)
    git_in(repo, "add", *files.keys())
    git_in(repo, "commit", "-m", "add new.py")
    # #2354: every committed fix cycle now pushes, so the feature branch needs
    # a real origin to push to.
    add_bare_origin(repo)
    return repo


def _task(*, scope_hint: str | None = None) -> TicketTask:
    return _make_ticket_task(
        ticket_id="T-1", client="test", stage=Stage.REVIEW, scope_hint=scope_hint
    )


def _finding_dict(
    *, severity: str, line: int, evidence: str, summary: str
) -> dict[str, object]:
    return {
        "severity": severity,
        "file": "new.py",
        "line_start": line,
        "line_end": line,
        "summary": summary,
        "consequence": "it breaks",
        "suggested_fix": "fix it",
        "evidence": evidence,
        "confidence": "HIGH",
    }


_MF_A = _finding_dict(
    severity="MUST_FIX", line=1, evidence="def broken():", summary="MFA"
)
_MF_B = _finding_dict(severity="MUST_FIX", line=2, evidence="return 1", summary="MFB")
_SF = _finding_dict(
    severity="SHOULD_FIX", line=1, evidence="def broken():", summary="SFN"
)


def _doc(findings: list[dict[str, object]]) -> str:
    return json.dumps(
        {
            "reviewer_role": "Code Quality Reviewer",
            "status": "ok",
            "detail": "reviewed; no issues found.",
            "findings": findings,
        }
    )


# #1714: a MUST_FIX that fails a mechanical check never reaches
# `verdict.must_fix` and must never enter the fix loop. The check exercised
# here is `unknown_file`: the cited path is in neither the captured diff nor
# the worktree on disk. (#2099 moved `evidence_not_in_diff` — this fixture's
# original defect — out of the mechanically-rejected set and into
# adjudication, so it no longer exercises the park; the park is unchanged.)
_MF_MECHANICAL_DEFECT: dict[str, object] = {
    "severity": "MUST_FIX",
    "file": "src/cw/not_in_diff_or_worktree.py",
    "line_start": 1,
    "line_end": 1,
    "summary": "MFX-mechanically-rejected",
    "consequence": "it breaks",
    "suggested_fix": "fix it",
    "evidence": "def broken():",
    "confidence": "HIGH",
}

_MF_DOC = _doc([_MF_A])
_MF_AB_DOC = _doc([_MF_A, _MF_B])
_MF_SF_DOC = _doc([_MF_A, _SF])
_SF_DOC = _doc([_SF])
_CLEAN_DOC = _doc([])
_MF_MECH_REJECTED_DOC = _doc([_MF_MECHANICAL_DEFECT])


class _FixLoopRunner:
    """CodexRunner double for the fix loop.

    Review and probe calls return the review doc for the current pass; the
    pass index advances after each fix invocation. Fix calls (told apart by
    the shared :func:`_is_fix_argv`, never by a sandbox value) run the queued
    behavior — a
    ``CodexRunResult``, or a ``(worktree, argv) -> CodexRunResult`` callable that
    may mutate the worktree — defaulting to a no-op success.
    """

    def __init__(
        self,
        review_docs: list[str],
        fix_behaviors: list[_FixBehavior] | None = None,
        *,
        review_stdout: str = "",
    ) -> None:
        self._review_docs = review_docs
        self._fix_behaviors = list(fix_behaviors or [])
        # #1710: JSONL audit stream every review invocation emits on stdout;
        # "" (the default) reproduces the pre-#1710 no-audit-stream shape.
        self._review_stdout = review_stdout
        self._pass = 0
        self._fix_i = 0
        self.calls: list[dict[str, object]] = []
        self.review_calls = 0
        self.fix_calls = 0

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        self.calls.append(
            {"argv": list(argv), "timeout": timeout_seconds, "stdin": stdin}
        )
        if _is_fix_argv(argv):
            self.fix_calls += 1
            behavior = (
                self._fix_behaviors[self._fix_i]
                if self._fix_i < len(self._fix_behaviors)
                else None
            )
            self._fix_i += 1
            self._pass += 1
            if callable(behavior):
                return behavior(worktree, argv)
            if isinstance(behavior, CodexRunResult):
                return behavior
            return CodexRunResult(returncode=0, stdout="", stderr="")
        self.review_calls += 1
        doc = self._review_docs[min(self._pass, len(self._review_docs) - 1)]
        return CodexRunResult(
            returncode=0,
            stdout=self._review_stdout,
            stderr="",
            output_file_content=doc,
        )


def _stub_prepared() -> SimpleNamespace:
    """The two `_ReviewPassInputs` fields the loop reads off `_rereview` (#1837)."""
    return SimpleNamespace(delta_diff=None, delta_changed_files=None)


def _run_loop(
    runner: CodexRunner,
    worktree: Path,
    *,
    budget: int | None = None,
    session_id: str = "sess-fix",
    fix_loop_enabled: bool = True,
    task: TicketTask | None = None,
    reasoning_effort: str | None = None,
    claim_tier_enabled: bool = False,
    disposition_drift_check_enabled: bool = True,
    stall_cycles: int | None = None,
    **guard_kwargs: object,
) -> tuple[AutoDevResult, ReviewVerdict | None]:
    """Run the loop; *guard_kwargs* (#2633: ``growth_budget_lines``,
    ``growth_guard_enabled``, ``snapshots``) are forwarded only when given.
    """
    extra: dict[str, object] = dict(guard_kwargs)
    if stall_cycles is not None:
        extra["stall_cycles"] = stall_cycles
    return run_review_with_fix_loop(
        runner=runner,
        task=task if task is not None else _task(),
        worktree=worktree,
        default_branch="main",
        base_branch="main",
        model=None,
        reasoning_effort=reasoning_effort,
        wall_clock_budget_seconds=budget,
        session_id=session_id,
        fix_loop_enabled=fix_loop_enabled,
        claim_tier_enabled=claim_tier_enabled,
        disposition_drift_check_enabled=disposition_drift_check_enabled,
        **extra,
    )


def _editor(
    filename: str = "fix.py", content: str = "patched = 1\n"
) -> Callable[[Path, list[str]], CodexRunResult]:
    def _edit(worktree: Path, _argv: list[str]) -> CodexRunResult:
        _write(worktree / filename, content)
        return CodexRunResult(returncode=0, stdout="", stderr="")

    return _edit


def _renamer(old: str, new: str) -> Callable[[Path, list[str]], CodexRunResult]:
    """Fix-behavior callable that ``git mv``s *old* to *new* in the worktree.

    Mirrors ``_editor``'s shape (a ``(worktree, argv) -> CodexRunResult``
    callable for ``_FixLoopRunner``'s ``fix_behaviors`` list) but exercises a
    rename (``cycle_touched_paths`` reports both sides, ``--no-renames``)
    instead of a plain add/modify.
    """

    def _rename(worktree: Path, _argv: list[str]) -> CodexRunResult:
        (worktree / new).parent.mkdir(parents=True, exist_ok=True)
        git_in(worktree, "mv", old, new)
        return CodexRunResult(returncode=0, stdout="", stderr="")

    return _rename


def _load_snapshot(session_id: str, cycle: int) -> ReviewVerdict:
    """Read back a persisted per-cycle verdict snapshot from the bundle dir."""
    path = diagnostics_bundle_dir(session_id) / _verdict_snapshot_filename(cycle)
    return ReviewVerdict.model_validate_json(path.read_text())


# ---------------------------------------------------------------------------
# TestFixCycleFloor
# ---------------------------------------------------------------------------


def _blocking_stub(
    worktree: Path,
) -> tuple[AutoDevResult, ReviewVerdict]:
    diff = _make_diff("def broken():", files={"new.py": [1]})
    doc = _make_reviewer_mf_doc()
    verdict = consolidate_verdict([doc], diff, reviewed_sha="sha0")
    result = make_blocked(
        ticket_id="T-1",
        worktree=worktree,
        reason=CODEX_MUST_FIX_FINDINGS,
        stage_reached="stage3_review",
    )
    return result, verdict


def _make_reviewer_mf_doc() -> ReviewerFindingsDocument:
    return _make_reviewer_doc(
        _make_finding(
            severity="MUST_FIX",
            file="new.py",
            line_start=1,
            line_end=1,
            evidence="def broken():",
        )
    )


class TestFixCycleFloor:
    def test_floor_parks_before_invoking_fix(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-floor")
        result0, verdict = _blocking_stub(worktree)
        monkeypatch.setattr(
            "cw.codex_fix_loop.review_pass.run_review", lambda **_k: (result0, verdict)
        )
        # deadline = 0 + 1000; remaining at loop = 1000 - 950 = 50 < 60.
        monkeypatch.setattr(
            "cw.codex_fix_loop._driver.time.monotonic", _Clock([0.0, 950.0])
        )
        runner = _SequencedRunner([])
        out, out_verdict = _run_loop(
            runner, worktree, budget=1000, session_id="s-floor"
        )

        assert len(runner.calls) == 0  # fix invocation never reached
        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_BUDGET_EXHAUSTED
        assert out.blocker.retry_eligible is True
        assert out_verdict is not None
        assert out_verdict.blocking is True
        # #1763: the budget-exhausted park is this session's terminal
        # disposition, so the last-persisted snapshot (cycle 0 — the floor
        # parks before any fix invocation) is marked terminal.
        assert _load_snapshot("s-floor", 0).is_terminal_snapshot is True

    def test_unlimited_budget_never_floors(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-floor-none")
        result0, verdict = _blocking_stub(worktree)
        monkeypatch.setattr(
            "cw.codex_fix_loop.review_pass.run_review", lambda **_k: (result0, verdict)
        )
        clean_result, clean_verdict = _stage_complete(worktree)
        monkeypatch.setattr(
            "cw.codex_fix_loop._driver._rereview",
            lambda **_k: (clean_result, clean_verdict, _stub_prepared()),
        )
        runner = _SequencedRunner([CodexRunResult(returncode=0, stdout="", stderr="")])
        out, _ = _run_loop(runner, worktree, budget=None, session_id="s-floor-none")

        # The fix invocation ran (floor never blocked it) and the loop cleared.
        assert len(runner.calls) == 1
        assert "workspace-write" in runner.calls[0]["argv"]  # type: ignore[operator]
        assert out.status == "stage_complete"

    def test_reasoning_effort_reaches_review_fix_and_rereview(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # One pinned effort must govern every codex call in the loop: the
        # cycle-0 review, the fix invocation, and the re-review.
        worktree = _worktree(make_git_repo, "wt-effort")
        result0, verdict = _blocking_stub(worktree)
        seen: dict[str, object] = {}

        def _review(**kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
            seen["review"] = kwargs["reasoning_effort"]
            return result0, verdict

        clean_result, clean_verdict = _stage_complete(worktree)

        def _rereview(**kwargs: object) -> tuple[object, object, object]:
            seen["rereview"] = kwargs["reasoning_effort"]
            return clean_result, clean_verdict, _stub_prepared()

        monkeypatch.setattr("cw.codex_fix_loop.review_pass.run_review", _review)
        monkeypatch.setattr("cw.codex_fix_loop._driver._rereview", _rereview)
        runner = _SequencedRunner([CodexRunResult(returncode=0, stdout="", stderr="")])
        _run_loop(runner, worktree, session_id="s-effort", reasoning_effort="max")

        assert seen == {"review": "max", "rereview": "max"}
        fix_argv = runner.calls[0]["argv"]
        assert "model_reasoning_effort=max" in fix_argv  # type: ignore[operator]

    @pytest.mark.parametrize(
        ("limit_kwargs", "expected"),
        [({"max_prompt_chars": 4321}, 4321), ({}, None)],
        ids=["given", "default"],
    )
    def test_cycle_zero_review_forwards_prompt_limit(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        limit_kwargs: dict[str, object],
        expected: int | None,
    ) -> None:
        """#2867: cycle 0's review gets the loop's ``max_prompt_chars`` verbatim.

        The codex lane binds the backend limit, so cycle 0 shards a diff over
        it (#2864's planner); the default ``None`` leaves it unsharded.
        """
        worktree = _worktree(make_git_repo, "wt-prompt-limit")
        result0, verdict = _blocking_stub(worktree)
        captured: list[dict[str, object]] = []

        def _review(**kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
            captured.append(dict(kwargs))
            return result0, verdict

        clean_result, clean_verdict = _stage_complete(worktree)
        monkeypatch.setattr("cw.codex_fix_loop.review_pass.run_review", _review)
        monkeypatch.setattr(
            "cw.codex_fix_loop._driver._rereview",
            lambda **_k: (clean_result, clean_verdict, _stub_prepared()),
        )
        runner = _SequencedRunner([CodexRunResult(returncode=0, stdout="", stderr="")])
        _run_loop(runner, worktree, session_id="s-prompt-limit", **limit_kwargs)

        [kwargs] = captured
        assert kwargs["max_prompt_chars"] == expected

    def test_floor_constant_is_two_role_floors(self) -> None:
        assert FIX_CYCLE_FLOOR_SECONDS == 2 * _MIN_ROLE_TIMEOUT_SECONDS == 60

    def test_floor_uses_strict_less_than(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # remaining == floor exactly must NOT park (uses <, not <=).
        worktree = _worktree(make_git_repo, "wt-floor-eq")
        result0, verdict = _blocking_stub(worktree)
        monkeypatch.setattr(
            "cw.codex_fix_loop.review_pass.run_review", lambda **_k: (result0, verdict)
        )
        clean_result, clean_verdict = _stage_complete(worktree)
        monkeypatch.setattr(
            "cw.codex_fix_loop._driver._rereview",
            lambda **_k: (clean_result, clean_verdict, _stub_prepared()),
        )
        # deadline 1000; remaining = 1000 - 940 = 60 == floor → not floored.
        monkeypatch.setattr(
            "cw.codex_fix_loop._driver.time.monotonic", _Clock([0.0, 940.0])
        )
        runner = _SequencedRunner([CodexRunResult(returncode=0, stdout="", stderr="")])
        out, _ = _run_loop(runner, worktree, budget=1000, session_id="s-floor-eq")

        assert len(runner.calls) == 1  # fix invocation reached
        assert out.status == "stage_complete"


def _stage_complete(worktree: Path) -> tuple[AutoDevResult, ReviewVerdict]:
    diff = _make_diff("def broken():", files={"new.py": [1]})
    doc = _make_reviewer_doc(reviewer_role="Code Quality Reviewer")
    result, verdict = synthesize_codex_review_result(
        task=_task(),
        worktree=worktree,
        documents=[doc],
        failures=[],
        diff=diff,
        reviewed_sha="sha-clean",
        session_id="s-stage-complete",
        default_branch="main",
        fix_loop_enabled=True,
    )
    assert verdict is not None
    return result, verdict


# ---------------------------------------------------------------------------
# TestFixInvocation
# ---------------------------------------------------------------------------


class TestFixInvocation:
    def test_fix_argv_is_workspace_write_not_read_only(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-argv")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])
        _run_loop(runner, worktree, session_id="s-argv")

        fix_calls = [c for c in runner.calls if "workspace-write" in c["argv"]]  # type: ignore[operator]
        assert fix_calls
        for call in fix_calls:
            assert "read-only" not in call["argv"]  # type: ignore[operator]
            assert "-o" not in call["argv"]  # type: ignore[operator]

    def test_fix_prompt_excludes_should_fix(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-prompt")
        runner = _FixLoopRunner([_MF_SF_DOC, _CLEAN_DOC])
        _run_loop(runner, worktree, session_id="s-prompt")

        fix_call = next(c for c in runner.calls if "workspace-write" in c["argv"])  # type: ignore[operator]
        prompt = fix_call["stdin"]
        assert isinstance(prompt, str)
        assert "MFA" in prompt  # the MUST_FIX finding's summary
        assert "SFN" not in prompt  # the SHOULD_FIX finding's summary excluded

    def test_fix_timeout_parks_retry_eligible_with_bundle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-timeout")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-fix-timeout")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == "codex_timeout"
        assert out.blocker.retry_eligible is True
        assert out.next_actions == _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS
        bundle = diagnostics_bundle_dir("s-fix-timeout")
        assert list(bundle.glob("fix-cycle-1-timeout-*.json"))

    def test_fix_error_parks_for_operator(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-error")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-fix-error")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == "codex_error"
        # A hard error is not transient → not retry-eligible.
        assert out.blocker.retry_eligible is None
        assert out.next_actions == _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS
        bundle = diagnostics_bundle_dir("s-fix-error")
        assert list(bundle.glob("fix-cycle-1-nonzero_exit-*.json"))

    def test_park_argv_retains_host_safety_policy_and_effort_pin(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#1711: park diagnostics use the host-safe fix builder."""
        worktree = _worktree(make_git_repo, "wt-fix-park-argv")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )
        _run_loop(
            runner, worktree, session_id="s-fix-park-argv", reasoning_effort="high"
        )

        (path,) = diagnostics_bundle_dir("s-fix-park-argv").glob(
            "fix-cycle-1-nonzero_exit-*.json"
        )
        argv = json.loads(path.read_text(encoding="utf-8"))["argv_sanitized"]
        assert "--ignore-user-config" not in argv
        assert "--strict-config" not in argv
        assert "model_reasoning_effort=high" in argv

    def test_fix_capacity_failure_keeps_todays_classification_with_jsonl_stdout(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#3063 (R5): ``--json`` makes the fix stdout JSONL; classification holds.

        ``_park_invocation_failure`` calls only ``_classify_codex_failure``, which
        reads the exit code, timeout and ``-o`` file: the capacity and
        input-too-large refinements (``_is_model_capacity_error`` and friends)
        run on the reviewer roles and the PLAN, IMPL and FINALIZE turns, never
        here. So a capacity ``turn.failed`` on a fix turn is still a plain
        ``nonzero_exit`` / ``codex_error`` park, with the JSONL in the
        diagnostics ``stdout_excerpt``. Wiring the refinement into the fix park
        would be a behaviour change and is filed as debt, not done here.
        """
        worktree = _worktree(make_git_repo, "wt-fix-capacity")
        capacity = codex_audit_fixture("capacity_turn_failed.jsonl")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout=capacity, stderr="")],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-fix-capacity")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == "codex_error"
        assert out.blocker.reason != CODEX_MODEL_CAPACITY
        bundle = diagnostics_bundle_dir("s-fix-capacity")
        (path,) = bundle.glob("fix-cycle-1-nonzero_exit-*.json")
        assert "turn.failed" in path.read_text()

    def test_fix_turns_record_usage_under_the_fix_stage(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#3063: the driver relabels the shared runner, so fix turns are FIX."""
        worktree = _worktree(make_git_repo, "wt-fix-usage")
        acc = UsageAccumulator("s-fix-usage", "T-fix", {})
        fix_stdout = codex_usage_stdout(input_tokens=1000, output_tokens=100)
        runner = acc.recording_runner(
            UsageStage.REVIEW_ROLE,
            _FixLoopRunner(
                [_MF_DOC],
                fix_behaviors=[
                    CodexRunResult(returncode=1, stdout=fix_stdout, stderr="")
                ],
            ),
        )
        _run_loop(runner, worktree, session_id="s-fix-usage")

        snapshot = acc.snapshot()
        assert snapshot is not None
        fix = snapshot.usage.by_stage[UsageStage.FIX]
        assert (fix.input_tokens, fix.output_tokens, fix.turns) == (1000, 100, 1)

    def test_fix_failure_diagnostics_argv_carries_real_effort_pin(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # #1711 operator ruling: a parked-failure diagnostic must report the
        # argv that actually ran, including the effort pin.
        worktree = _worktree(make_git_repo, "wt-fix-error-effort")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )
        _run_loop(
            runner, worktree, session_id="s-fix-error-effort", reasoning_effort="max"
        )

        bundle = diagnostics_bundle_dir("s-fix-error-effort")
        (path,) = bundle.glob("fix-cycle-1-nonzero_exit-*.json")
        assert "model_reasoning_effort=max" in path.read_text()

    def test_fix_failure_persists_cycle0_snapshot(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-error-snapshot")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-fix-error-snapshot")

        assert out.status == "blocked"
        bundle = diagnostics_bundle_dir("s-fix-error-snapshot")
        assert (bundle / _verdict_snapshot_filename(0)).exists()
        assert any("[diagnostics:" in h for h in out.friction_highlights)
        # #1763: the fix-failure park is terminal, so cycle 0's snapshot — the
        # only one written — carries the terminal marker.
        assert _load_snapshot("s-fix-error-snapshot", 0).is_terminal_snapshot is True
        assert any(_verdict_snapshot_filename(0) in h for h in out.friction_highlights)

    def test_successful_fix_with_change_commits_with_conventional_message(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-commit")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])
        _run_loop(runner, worktree, session_id="s-fix-commit")

        log = _git_sandbox.run("log", "--format=%s", cwd=str(worktree)).stdout
        import re

        commits = [line for line in log.splitlines() if line.startswith("fix(review):")]
        assert len(commits) == 1
        assert re.match(r"^fix\(review\): codex fix cycle \d+ — .+$", commits[0])

    def test_noop_fix_does_not_commit_but_still_counts(
        self,
        make_git_repo: Callable[..., Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        worktree = _worktree(make_git_repo, "wt-fix-noop")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])  # no-op fix, then clean
        with caplog.at_level(logging.WARNING, logger="cw.codex_fix_loop.commit"):
            out, _ = _run_loop(runner, worktree, session_id="s-fix-noop")

        log = _git_sandbox.run("log", "--format=%s", cwd=str(worktree)).stdout
        assert not any(line.startswith("fix(review):") for line in log.splitlines())
        assert any("produced no changes" in r.message for r in caplog.records)
        # The no-op cycle still counted: the loop reached a clean re-review at 1.
        assert out.status == "stage_complete"
        assert out.review.fix_cycles_used == 1

    def test_noop_fix_warning_names_the_approval_denial(
        self,
        make_git_repo: Callable[..., Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # #1767: a denied escalation exits 0 with an empty tree, so the no-op
        # warning (one shared text at both sites) ties it to its cause.
        assert "produced no changes" in commit._NO_CHANGES_WARNING
        assert "approval_policy=never" in commit._NO_CHANGES_WARNING
        worktree = _worktree(make_git_repo, "wt-fix-noop-hint")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])
        with caplog.at_level(logging.WARNING, logger="cw.codex_fix_loop.commit"):
            _run_loop(runner, worktree, session_id="s-fix-noop-hint")

        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "produced no changes" in m and "approval_policy=never denied it" in m
            for m in messages
        )

    def test_commit_exception_treated_as_fix_failure(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-commit-exc")

        def _boom(*_a: object, **_k: object) -> str | None:
            raise subprocess.CalledProcessError(1, ["git", "commit"], stderr="nope")

        monkeypatch.setattr("cw.codex_fix_loop.commit._commit_fix_cycle", _boom)
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])
        out, _ = _run_loop(runner, worktree, session_id="s-fix-commit-exc")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == "codex_error"  # runtime_error → codex_error
        bundle = diagnostics_bundle_dir("s-fix-commit-exc")
        assert list(bundle.glob("fix-cycle-1-runtime_error-*.json"))

    def test_commit_retries_once_after_hook_rewrite_then_succeeds(
        self,
        make_git_repo: Callable[..., Path],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A pre-commit hook that rewrites a file and fails once must not park.

        Mirrors ruff-format's real behavior: it exits non-zero on the pass
        where it changes something, then succeeds on a clean re-run.
        """
        import logging

        worktree = _worktree(make_git_repo, "wt-fix-commit-hook-retry")
        _install_pre_commit_hook(
            worktree,
            "#!/bin/sh\n"
            'counter="$(git rev-parse --git-dir)/pre-commit-calls"\n'
            'if [ -f "$counter" ]; then\n'
            "  exit 0\n"
            "fi\n"
            'echo 1 > "$counter"\n'
            'echo "# rewritten by hook" >> new.py\n'
            "exit 1\n",
        )
        _write(worktree / "fix.py", "patched = 1\n")
        git_in(worktree, "add", "fix.py")

        with caplog.at_level(logging.WARNING, logger="cw.codex_fix_loop.commit"):
            sha = _commit_fix_cycle(
                worktree,
                cycle=1,
                findings=[_make_finding()],
                measured_paths=_measured_from_head(worktree),
            )

        assert sha is not None
        assert sha == git_in(worktree, "rev-parse", "HEAD")
        assert any("retrying once" in r.message for r in caplog.records)
        # The hook's own rewrite (new.py) rode along in the retried commit.
        committed_files = _git_sandbox.run(
            "show", "--name-only", "--format=", sha, cwd=str(worktree)
        ).stdout.split()
        assert "new.py" in committed_files
        assert "fix.py" in committed_files

    def test_commit_hook_failure_persists_after_retry_raises(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """A hook that fails every time is a real error, not a retry target.

        The retry must fire exactly once — verified via the hook's own call
        counter — and the second failure must propagate as
        ``CalledProcessError``, unchanged from pre-retry behavior.
        """
        worktree = _worktree(make_git_repo, "wt-fix-commit-hook-persistent")
        _install_pre_commit_hook(
            worktree,
            "#!/bin/sh\n"
            'counter="$(git rev-parse --git-dir)/pre-commit-calls"\n'
            'if [ -f "$counter" ]; then\n'
            '  count=$(cat "$counter")\n'
            "else\n"
            "  count=0\n"
            "fi\n"
            'echo $((count + 1)) > "$counter"\n'
            "exit 1\n",
        )
        _write(worktree / "fix.py", "patched = 1\n")
        git_in(worktree, "add", "fix.py")

        measured = _measured_from_head(worktree)
        with pytest.raises(subprocess.CalledProcessError):
            _commit_fix_cycle(
                worktree, cycle=1, findings=[_make_finding()], measured_paths=measured
            )

        counter_path = worktree / ".git" / "pre-commit-calls"
        assert counter_path.read_text().strip() == "2"

    def test_commit_fix_cycle_pushes_after_commit(
        self, make_git_repo_with_origin: Callable[..., tuple[Path, Path]]
    ) -> None:
        """#2354: a committed fix cycle lands on origin, not only locally."""
        worktree, origin = make_git_repo_with_origin("wt-fix-commit-push")
        _write(worktree / "fix.py", "patched = 1\n")

        sha = _commit_fix_cycle(
            worktree,
            cycle=1,
            findings=[_make_finding()],
            measured_paths=_measured_from_head(worktree),
        )

        assert sha is not None
        assert git_in(origin, "rev-parse", "refs/heads/feature") == sha

    def test_commit_fix_cycle_ignores_an_inherited_git_dir(
        self,
        make_git_repo: Callable[..., Path],
        make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2264: a hook's ``GIT_DIR`` cannot steer the fix commit elsewhere.

        With the decoy's ``GIT_DIR`` inherited, an unsanitized ``git status``
        reads the (clean) decoy and skips the commit; an unsanitized ``git
        commit`` would land in the decoy. Either way the target's fix would be
        stranded.
        """
        worktree, origin = make_git_repo_with_origin("wt-fix-commit-hostile")
        decoy = make_git_repo("wt-fix-commit-decoy")
        commit_tracked_file(decoy, "decoy.py", "decoy = True\n")
        decoy_head = git_in(decoy, "rev-parse", "HEAD")
        _write(worktree / "fix.py", "patched = 1\n")
        measured = _measured_from_head(worktree)
        monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(decoy))

        sha = _commit_fix_cycle(
            worktree, cycle=1, findings=[_make_finding()], measured_paths=measured
        )

        assert sha is not None
        assert sha == git_in(worktree, "rev-parse", "HEAD")
        assert git_in(origin, "rev-parse", "refs/heads/feature") == sha
        assert git_in(decoy, "rev-parse", "HEAD") == decoy_head

    def test_run_fix_and_commit_parks_on_push_failure(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        """#2354: a failed push parks exactly like a failed commit does.

        Same ``codex_error`` reason and ``runtime_error`` diagnostics bundle as
        ``test_commit_exception_treated_as_fix_failure`` — proof that
        ``_run_fix_and_commit``'s existing ``except`` needed no change.
        """
        worktree = _worktree(make_git_repo, "wt-fix-push-fail")
        git_in(worktree, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=[_editor()])
        out, _ = _run_loop(runner, worktree, session_id="s-fix-push-fail")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == "codex_error"  # runtime_error → codex_error
        bundle = diagnostics_bundle_dir("s-fix-push-fail")
        assert list(bundle.glob("fix-cycle-1-runtime_error-*.json"))
        log = git_in(worktree, "log", "--format=%s")
        assert log.splitlines()[0].startswith("fix(review): codex fix cycle 1")


# ---------------------------------------------------------------------------
# TestFixLoopDispositionTracking
# ---------------------------------------------------------------------------


def _track_cycle0(
    open_findings: dict[object, AcceptedFinding], accepted: list[AcceptedFinding]
) -> dict[object, AcceptedFinding]:
    """`_track_open_findings` on the cycle-0 (no-delta) seeding path (#1837)."""
    return _track_open_findings(
        open_findings,
        accepted,
        delta_diff=None,
        delta_changed_files=None,
        debt_ledger={},
        previous_reviewed_sha=None,
        reviewed_sha="sha0",
        worktree=Path(),
        ticket_id="1837",
    )


def _accepted(finding_dict: dict[str, object]) -> AcceptedFinding:
    return AcceptedFinding(
        finding=_make_finding(**finding_dict), reviewers=["Code Quality Reviewer"]
    )


class TestFixLoopDispositionTracking:
    def test_finding_absent_next_cycle_is_dropped(self) -> None:
        af = _accepted(_MF_A)
        open_findings = {_open_finding_key(af.finding): af}
        # Next cycle's accepted set no longer contains the finding → dropped.
        updated = _track_cycle0(open_findings, [])
        assert updated == {}

    def test_finding_first_seen_later_cycle_is_tracked(self) -> None:
        af = _accepted(_MF_B)
        updated = _track_cycle0({}, [af])
        assert _open_finding_key(af.finding) in updated

    def test_should_fix_never_enters_tracker(self) -> None:
        sf = _accepted(_SF)
        updated = _track_cycle0({}, [sf])
        assert updated == {}

    def test_suppressed_must_fix_never_enters_tracker(self) -> None:
        """#1814: a voided MUST_FIX must not be handed to the fix agent.

        Before this ticket the filter read ``severity == MUST_FIX`` with no
        disposition check, so a finding ``apply_voided_suppression`` had just
        stamped ``"rejected"`` — already removed from ``must_fix``/``blocking``
        — was still tracked as open and fed to the next cycle's fix prompt.
        """
        voided = _accepted(_MF_A).model_copy(
            update={
                "disposition": "rejected",
                "disposition_detail": "suppressed: voided by operator comment",
            }
        )
        still_open = _accepted(_MF_B)

        updated = _track_cycle0({}, [voided, still_open])

        assert list(updated) == [_open_finding_key(still_open.finding)]

    def test_previously_tracked_finding_drops_out_once_voided(self) -> None:
        """A void landing mid-loop retires an already-tracked finding."""
        af = _accepted(_MF_A)
        open_findings = {_open_finding_key(af.finding): af}
        voided = af.model_copy(
            update={
                "disposition": "rejected",
                "disposition_detail": "suppressed: voided by operator comment",
            }
        )

        assert _track_cycle0(open_findings, [voided]) == {}


class TestVoidedFindingNeverEngagesFixLoop:
    """#1814: a cycle-0 MUST_FIX the operator already voided ends the run."""

    def test_voided_sole_must_fix_returns_with_zero_fix_cycles(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-voided-no-loop")
        monkeypatch.setattr(
            "cw.codex_review._context.core._load_voided_findings",
            lambda *_a, **_kw: [
                _make_voided_finding(
                    severity="MUST_FIX",
                    file="new.py",
                    summary="MFA",
                    evidence="def broken():",
                )
            ],
        )
        runner = _FixLoopRunner([_MF_DOC])

        result, verdict = _run_loop(runner, worktree)

        assert runner.fix_calls == 0
        assert result.status == "stage_complete"
        assert verdict is not None
        assert verdict.blocking is False
        assert verdict.accepted[0].disposition == "rejected"


# ---------------------------------------------------------------------------
# TestMustFixInitialSnapshot
# ---------------------------------------------------------------------------


class TestMustFixInitialSnapshot:
    def test_new_finding_in_later_cycle_does_not_inflate_initial(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-snap-new")
        # cycle 0 sees only MF_A; from the 4th review pass a new MF_B appears.
        runner = _FixLoopRunner(
            [_MF_DOC, _MF_DOC, _MF_DOC, _MF_AB_DOC, _MF_AB_DOC, _MF_AB_DOC]
        )
        out, verdict = _run_loop(runner, worktree, session_id="s-snap-new")

        assert out.status == "blocked"
        # must_fix_initial is cycle 0's snapshot (1), unaffected by later cycles.
        assert out.review.must_fix_initial == 1
        # #1837: MF_B first appears at a later cycle on code no fix cycle
        # touched, so the admission gate records it as debt instead of letting
        # it join the survivor set. Only cycle 0's MF_A is deferred.
        assert out.review.deferred == 1
        assert verdict is not None
        assert [r.summary for r in verdict.debt] == ["MFB"]
        assert out.review.fix_cycles_used == _MAX_FIX_CYCLES

    def test_cycle0_survivor_counted_in_both_initial_and_deferred(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-snap-survive")
        runner = _FixLoopRunner([_MF_DOC])  # MF_A never clears
        out, _ = _run_loop(runner, worktree, session_id="s-snap-survive")

        assert out.review.must_fix_initial == 1
        assert out.review.deferred == 1


# ---------------------------------------------------------------------------
# TestDeferredCumulativeTracking
# ---------------------------------------------------------------------------


class TestDeferredCumulativeTracking:
    def test_deferred_counts_distinct_cycle0_findings(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-defer-distinct")
        # Both MF_A and MF_B are open from cycle 0 and never clear.
        runner = _FixLoopRunner([_MF_AB_DOC])
        out, _ = _run_loop(runner, worktree, session_id="s-defer-distinct")
        assert out.review.deferred == 2

    def test_later_cycle_out_of_delta_finding_is_recorded_not_deferred(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#1837: a finding no fix cycle caused becomes debt, not a survivor."""
        worktree = _worktree(make_git_repo, "wt-defer-late")
        # MF_A open throughout; MF_B arrives from pass 3 on untouched code.
        runner = _FixLoopRunner(
            [_MF_DOC, _MF_DOC, _MF_DOC, _MF_AB_DOC, _MF_AB_DOC, _MF_AB_DOC]
        )
        out, verdict = _run_loop(runner, worktree, session_id="s-defer-late")
        assert out.review.deferred == 1
        assert verdict is not None
        assert [r.summary for r in verdict.debt] == ["MFB"]

    def test_flapping_finding_recorded_once_at_cap(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-defer-flap")
        # MF_B present@0, gone@1-3, back@4-5. MF_A keeps the loop alive.
        runner = _FixLoopRunner(
            [_MF_AB_DOC, _MF_DOC, _MF_DOC, _MF_DOC, _MF_AB_DOC, _MF_AB_DOC]
        )
        out, verdict = _run_loop(runner, worktree, session_id="s-defer-flap")
        # #1837: dropping out and coming back makes MF_B new again, and it is
        # out of every delta, so it is recorded rather than re-deferred --
        # exactly once, despite being re-raised on two separate cycles.
        assert out.review.deferred == 1
        assert verdict is not None
        assert [r.summary for r in verdict.debt] == ["MFB"]


# ---------------------------------------------------------------------------
# TestFixLoopBlockingIndependentOfDisposition
# ---------------------------------------------------------------------------


class TestFixLoopBlockingIndependentOfDisposition:
    def test_capped_verdict_blocking_despite_unresolved_stamp(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-blocking")
        runner = _FixLoopRunner([_MF_DOC])
        out, verdict = _run_loop(runner, worktree, session_id="s-blocking")

        assert out.status == "blocked"
        assert verdict is not None
        # Survivors are stamped disposition="unresolved" for reporting.
        mf_accepted = [
            af for af in verdict.accepted if af.finding.severity == "MUST_FIX"
        ]
        assert mf_accepted
        assert all(af.disposition == "unresolved" for af in mf_accepted)
        # A NAIVE re-derivation off the disposition-stamped list reads False...
        naive_blocking = bool(
            [
                af
                for af in verdict.accepted
                if af.finding.severity == "MUST_FIX" and af.disposition != "unresolved"
            ]
        )
        assert naive_blocking is False
        # ...but the authoritative, open_findings-derived verdict is blocking.
        assert verdict.blocking is True
        assert verdict.must_fix


# ---------------------------------------------------------------------------
# TestFixLoopCapAndEscalation
# ---------------------------------------------------------------------------


class TestFixLoopCapAndEscalation:
    def test_cap_parks_with_full_cycle_count_and_verdict_details(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-cap")
        runner = _FixLoopRunner([_MF_DOC])
        out, _verdict = _run_loop(runner, worktree, session_id="s-cap")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert out.review.fix_cycles_used == _MAX_FIX_CYCLES
        assert out.health.fix_loop_escalated is True
        assert runner.fix_calls == _MAX_FIX_CYCLES
        assert out.next_actions == _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS
        # details render the survivor verdict comment.
        assert "BLOCKING" in out.blocker.details

    def test_clean_exit_cycle_two_not_escalated(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-clean2")
        runner = _FixLoopRunner([_MF_DOC, _MF_DOC, _CLEAN_DOC])
        out, verdict = _run_loop(runner, worktree, session_id="s-clean2")

        assert out.status == "stage_complete"
        assert out.blocker is None
        assert out.review.fix_cycles_used == 2
        assert out.health.fix_loop_escalated is False
        assert runner.fix_calls == 2
        # #1705 bug #2: the returned *verdict* (not just out.review) must
        # carry the finalized cross-cycle counts — _clean_exit previously
        # stamped review onto the AutoDevResult but returned the stale
        # cycle-terminal ReviewVerdict unchanged.
        assert verdict is not None
        assert verdict.review.must_fix_initial == 1
        assert verdict.review.fix_cycles_used == 2

    def test_clean_exit_cycle_three_is_escalated(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-clean3")
        runner = _FixLoopRunner([_MF_DOC, _MF_DOC, _MF_DOC, _CLEAN_DOC])
        out, _ = _run_loop(runner, worktree, session_id="s-clean3")

        assert out.status == "stage_complete"
        assert out.review.fix_cycles_used == 3
        assert out.health.fix_loop_escalated is True
        assert _ESCALATE_AT_CYCLE == 3

    def test_capped_run_review_counts_snapshot(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-cap-counts")
        runner = _FixLoopRunner([_MF_DOC])
        out, _ = _run_loop(runner, worktree, session_id="s-cap-counts")
        assert out.review.must_fix_initial == 1
        assert out.review.deferred == 1
        assert out.review.fix_cycles_used == 5

    def test_clean_exit_persists_snapshot_for_every_cycle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-clean2-snapshot")
        runner = _FixLoopRunner([_MF_DOC, _MF_DOC, _CLEAN_DOC])
        out, _verdict = _run_loop(runner, worktree, session_id="s-clean2-snapshot")

        assert out.status == "stage_complete"
        assert out.review.fix_cycles_used == 2
        bundle = diagnostics_bundle_dir("s-clean2-snapshot")
        # Every cycle (0 through the terminal cycle) gets its own snapshot,
        # not just cycle 0 — the pointer in friction_highlights now names the
        # latest (terminal) cycle's file, cycle 2.
        assert (bundle / _verdict_snapshot_filename(0)).exists()
        assert (bundle / _verdict_snapshot_filename(1)).exists()
        assert (bundle / _verdict_snapshot_filename(2)).exists()
        assert any("[diagnostics:" in h for h in out.friction_highlights)
        assert any(
            "cycle-2 MUST_FIX findings snapshot persisted" in h
            for h in out.friction_highlights
        )

    def test_capped_run_persists_latest_cycle_snapshot(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-cap-snapshot")
        runner = _FixLoopRunner([_MF_DOC])
        out, _verdict = _run_loop(runner, worktree, session_id="s-cap-snapshot")

        assert out.status == "blocked"
        bundle = diagnostics_bundle_dir("s-cap-snapshot")
        # A capped run exhausts every cycle up to the cap, so the terminal
        # pointer names the last (cycle _MAX_FIX_CYCLES) snapshot, not cycle 0.
        assert (bundle / _verdict_snapshot_filename(_MAX_FIX_CYCLES)).exists()
        assert any("[diagnostics:" in h for h in out.friction_highlights)
        assert any(
            f"cycle-{_MAX_FIX_CYCLES} MUST_FIX findings snapshot persisted" in h
            for h in out.friction_highlights
        )
        # #1763: only the cap-exhausted terminal cycle's file is marked
        # terminal; every superseded intermediate stays False.
        assert (
            _load_snapshot("s-cap-snapshot", _MAX_FIX_CYCLES).is_terminal_snapshot
            is True
        )
        assert _load_snapshot("s-cap-snapshot", 0).is_terminal_snapshot is False
        assert any(
            _verdict_snapshot_filename(_MAX_FIX_CYCLES) in h
            for h in out.friction_highlights
        )

    def test_cycle0_snapshot_content_matches_original_findings_after_fix(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-snapshot-content")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])
        out, verdict = _run_loop(runner, worktree, session_id="s-snapshot-content")

        assert out.status == "stage_complete"
        assert verdict is not None
        assert not verdict.must_fix  # terminal state cleared the finding

        bundle = diagnostics_bundle_dir("s-snapshot-content")
        snapshot_path = bundle / _verdict_snapshot_filename(0)
        snapshot = ReviewVerdict.model_validate_json(snapshot_path.read_text())
        assert any(f.summary == "MFA" for f in snapshot.must_fix)
        assert any(af.finding.summary == "MFA" for af in snapshot.accepted)
        # #1763: cycle 0 was superseded by cycle 1's clean rereview, so it is
        # explicitly NOT the terminal snapshot.
        assert snapshot.is_terminal_snapshot is False
        assert _load_snapshot("s-snapshot-content", 1).is_terminal_snapshot is True

    def test_unparseable_rereview_persists_cycle0_snapshot(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-rereview-fail-snapshot")
        runner = _FixLoopRunner([_MF_DOC, "not json{{"])
        out, verdict = _run_loop(
            runner, worktree, session_id="s-rereview-fail-snapshot"
        )

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert verdict is None
        bundle = diagnostics_bundle_dir("s-rereview-fail-snapshot")
        # The failed rereview never reaches the per-cycle persist call, so the
        # pointer still names cycle 0's snapshot — the only one written.
        assert (bundle / _verdict_snapshot_filename(0)).exists()
        assert not (bundle / _verdict_snapshot_filename(1)).exists()
        assert any("[diagnostics:" in h for h in out.friction_highlights)
        # #1763: this park's `Blocker.details` comes from
        # `_format_failures_detail`, NOT from any persisted verdict, so no
        # snapshot is finalized — cycle 0's stays explicitly non-terminal
        # rather than being falsely promoted.
        assert (
            _load_snapshot("s-rereview-fail-snapshot", 0).is_terminal_snapshot is False
        )

    def test_cycle0_snapshot_write_failure_does_not_block_loop(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """``_persist_cycle_snapshot`` never-raises: an ``OSError`` during the
        write is logged and swallowed, and the loop still returns its normal
        parked result with the pointer text in ``friction_highlights`` (the
        pointer is returned unconditionally per the plan's Adopted
        Assumption #1 — never-raise takes priority over pointer-text
        precision on this rare write-failure path)."""
        worktree = _worktree(make_git_repo, "wt-snapshot-write-fail")

        def _boom(*_a: object, **_k: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.codex_fix_loop.snapshot.write_review_verdict", _boom)
        runner = _FixLoopRunner([_MF_DOC])

        import logging

        with caplog.at_level(logging.WARNING):
            out, _verdict = _run_loop(
                runner, worktree, session_id="s-snapshot-write-fail"
            )

        assert out.status == "blocked"
        assert any("[diagnostics:" in h for h in out.friction_highlights)
        assert any(
            "cycle-0 findings snapshot write failed" in r.getMessage()
            for r in caplog.records
        )

    def test_later_cycle_snapshot_write_failure_does_not_block_loop(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A write failure on a fix-cycle snapshot (not just cycle 0) is
        equally never-raising: cycle 0's write succeeds, cycle 1's is made to
        fail, and the loop still completes with cycle 0's snapshot on disk,
        no cycle-1 snapshot, and the failure logged for the correct cycle."""
        worktree = _worktree(make_git_repo, "wt-snapshot-write-fail-later")
        real_write = write_review_verdict

        def _fail_after_cycle0(verdict: ReviewVerdict, path: Path) -> None:
            if path.name == _verdict_snapshot_filename(0):
                real_write(verdict, path)
                return
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr(
            "cw.codex_fix_loop.snapshot.write_review_verdict", _fail_after_cycle0
        )
        runner = _FixLoopRunner([_MF_DOC])

        import logging

        with caplog.at_level(logging.WARNING):
            out, _verdict = _run_loop(
                runner, worktree, session_id="s-snapshot-write-fail-later"
            )

        assert out.status == "blocked"
        bundle = diagnostics_bundle_dir("s-snapshot-write-fail-later")
        assert (bundle / _verdict_snapshot_filename(0)).exists()
        assert not (bundle / _verdict_snapshot_filename(1)).exists()
        assert any(
            "cycle-1 findings snapshot write failed" in r.getMessage()
            for r in caplog.records
        )


# ---------------------------------------------------------------------------
# TestFixLoopDivergence — #2394
# ---------------------------------------------------------------------------

_GROWN_LINES_PER_CYCLE = 100


def _grown_content(cycle: int, lines: int = _GROWN_LINES_PER_CYCLE) -> str:
    return "".join(f"grown_{cycle}_{i} = {i}\n" for i in range(lines))


def _grown_finding(cycle: int) -> dict[str, object]:
    """A MUST_FIX anchored in the file fix cycle *cycle* itself created."""
    return {
        **_finding_dict(
            severity="MUST_FIX",
            line=1,
            evidence=f"grown_{cycle}_0 = 0",
            summary=f"self-inflicted issue from cycle {cycle}",
        ),
        "file": f"fix{cycle}.py",
    }


def _growing_editors(cycles: int) -> list[_FixBehavior]:
    return [
        _editor(filename=f"fix{cycle}.py", content=_grown_content(cycle))
        for cycle in range(1, cycles + 1)
    ]


def _cumulative_editors(
    cycles: int, lines: int = 12, *, base: str = _CONTENT
) -> list[_FixBehavior]:
    """#2648: cycle n rewrites ``new.py`` keeping its original lines plus
    *lines* new ones per cycle so far, so every cycle nets +*lines*.
    """
    return [
        _editor(
            "new.py",
            base + "".join(_grown_content(c, lines=lines) for c in range(1, n + 1)),
        )
        for n in range(1, cycles + 1)
    ]


# #2666: six- and thirty-line originals, so ranged anchors are valid lines.
_SIX_LINE_CONTENT = "def broken():\n" + "".join(
    f"    v{i} = {i}\n" for i in range(1, 6)
)
_THIRTY_LINE_CONTENT = "def broken():\n" + "".join(
    f"    v{i} = {i}\n" for i in range(1, 30)
)


def _finding_ranged(start: int, end: int) -> dict[str, object]:
    return {**_MF_A, "line_start": start, "line_end": end}


# #2665: a loop-added module-level name big enough to clear the relative
# divergence bar (a constant, so the added lines never resemble `def broken():`).
_FOLD_ROSTER = "_fold_roster = [\n" + "".join(f"    {i},\n" for i in range(120)) + "]\n"


class TestFixLoopDivergence:
    def test_six_line_anchor_sequence_parks_at_relative_threshold(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # #2666: a six-line original anchor makes the threshold 48, so cumulative
        # 48 does not trip (48 > 48 is false) and cumulative 60 at cycle 5 does.
        worktree = _worktree(make_git_repo, "wt-diverge-six", content=_SIX_LINE_CONTENT)
        runner = _FixLoopRunner(
            [_doc([_finding_ranged(1, 6)])],
            fix_behaviors=_cumulative_editors(5, base=_SIX_LINE_CONTENT),
        )

        out, _ = _run_loop(runner, worktree, session_id="s-diverge-six")

        assert out.blocker is not None
        assert out.blocker.reason == FIX_LOOP_DIVERGING
        assert runner.fix_calls == 5
        assert out.blocker.details is not None
        assert "(cumulative 60)" in out.blocker.details
        assert "Divergence threshold: 48 line(s)" in out.blocker.details

    def test_large_anchored_stall_does_not_park(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # #2666: a 30-line anchor keeps the absolute 150 bar, so a stalled cycle
        # of 60 lines does not park. A one-line anchor (threshold 40) would.
        worktree = _worktree(
            make_git_repo, "wt-diverge-large", content=_THIRTY_LINE_CONTENT
        )
        big = _doc([_finding_ranged(1, 30)])
        runner = _FixLoopRunner(
            [big, big, _CLEAN_DOC],
            fix_behaviors=[
                _cumulative_editors(1, lines=60, base=_THIRTY_LINE_CONTENT)[0],
                _editor("fix.py"),
            ],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-diverge-large")

        assert out.status == "stage_complete"
        assert runner.fix_calls == 2
        assert out.blocker is None
        assert (
            read_events(
                event_types=[OrchestratorEventType.FIX_LOOP_DIVERGENCE_DETECTED]
            )
            == []
        )

    def test_file_level_original_finding_keeps_absolute_threshold(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # #2666: an unanchored (file-level) original finding gives no relative
        # term, so the absolute 150 bar applies. Cumulative 60 would trip the
        # relative 40 bar if the finding were wrongly treated as anchored.
        worktree = _worktree(make_git_repo, "wt-diverge-file-level")
        file_level = {**_MF_A, "line_start": None, "line_end": None}
        runner = _FixLoopRunner(
            [_doc([file_level])], fix_behaviors=_cumulative_editors(5)
        )

        out, _ = _run_loop(runner, worktree, session_id="s-diverge-file-level")

        assert runner.fix_calls == _MAX_FIX_CYCLES
        assert out.blocker is None or out.blocker.reason != FIX_LOOP_DIVERGING
        assert (
            read_events(
                event_types=[OrchestratorEventType.FIX_LOOP_DIVERGENCE_DETECTED]
            )
            == []
        )

    def test_diverging_loop_parks_early_with_fix_loop_diverging(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-diverge")
        pre_loop_sha = git_in(worktree, "rev-parse", "HEAD")
        # Cycle-0's MUST_FIX never resolves; every re-review raises a fresh
        # delta-anchored finding on the code the latest fix cycle just added.
        runner = _FixLoopRunner(
            [_MF_DOC, *(_doc([_MF_A, _grown_finding(c)]) for c in range(1, 6))],
            fix_behaviors=_growing_editors(_MAX_FIX_CYCLES),
        )
        # growth_guard_enabled=False pins the absolute path: a 1-line anchor with
        # the relative threshold (#2666) would trip at cycle 1 instead.
        out, out_verdict = _run_loop(
            runner, worktree, session_id="s-diverge", growth_guard_enabled=False
        )

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == FIX_LOOP_DIVERGING
        assert runner.fix_calls == 2
        assert runner.fix_calls < _MAX_FIX_CYCLES
        assert out.review.fix_cycles_used == 2
        assert out_verdict is not None
        assert out_verdict.blocking is True
        details = out.blocker.details
        assert "BLOCKING" in details
        assert pre_loop_sha in details
        assert "cycle 1: MUST_FIX 1→2, originally-resolved 0, net lines +100" in details
        assert "cycle 2: MUST_FIX 2→2, originally-resolved 0, net lines +100" in details
        assert "(cumulative 200)" in details
        events = read_events(
            event_types=[OrchestratorEventType.FIX_LOOP_DIVERGENCE_DETECTED]
        )
        assert len(events) == 1
        assert events[0].correlation_id == "T-1"
        assert events[0].payload["pre_loop_head_sha"] == pre_loop_sha

    def test_converging_loop_with_growth_never_trips_divergence(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-converge-growth")
        # Stall, progress, stall, clean — the diff grows 100 lines every
        # cycle, but no two stalled cycles are ever consecutive.
        runner = _FixLoopRunner(
            [_MF_AB_DOC, _MF_AB_DOC, _MF_DOC, _MF_DOC, _CLEAN_DOC],
            fix_behaviors=_growing_editors(4),
        )
        # #2633: the legacy two-cycle tolerance (default is now 1).
        out, _verdict = _run_loop(
            runner, worktree, session_id="s-converge-growth", stall_cycles=2
        )

        assert out.status == "stage_complete"
        assert out.blocker is None
        assert out.review.fix_cycles_used == 4
        assert runner.fix_calls == 4
        assert (
            read_events(
                event_types=[OrchestratorEventType.FIX_LOOP_DIVERGENCE_DETECTED]
            )
            == []
        )

    def test_default_stalls_after_one_cycle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2633: one stalled, growing cycle parks and names the loop's findings."""
        worktree = _worktree(make_git_repo, "wt-stall-one")
        runner = _FixLoopRunner(
            [_MF_DOC, _doc([_MF_A, _grown_finding(1)])],
            fix_behaviors=[_editor("fix1.py", _grown_content(1) * 2)],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-stall-one")

        assert out.blocker is not None
        assert out.blocker.reason == FIX_LOOP_DIVERGING
        assert runner.fix_calls == 1
        assert "Findings generated by the loop's own code (1 of 2 open)" in (
            out.blocker.details
        )
        assert "fix1.py:1 self-inflicted issue from cycle 1" in out.blocker.details

    def test_laundered_original_parks_diverging(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2665: a reworded original citing the loop's own helper is no progress."""
        # The 30-line base keeps line 1 beyond the near-line snap to the added block.
        worktree = _worktree(make_git_repo, "wt-launder", content=_THIRTY_LINE_CONTENT)
        reworded = {
            **_MF_A,
            "summary": "MFA reworded: `_fold_roster` mishandles empty input",
        }
        runner = _FixLoopRunner(
            [_MF_DOC, _doc([reworded])],
            fix_behaviors=[_editor("new.py", _THIRTY_LINE_CONTENT + _FOLD_ROSTER)],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-launder")

        assert out.blocker is not None
        assert out.blocker.reason == FIX_LOOP_DIVERGING
        assert runner.fix_calls == 1
        assert out.blocker.details is not None
        assert "originally-resolved 1" in out.blocker.details
        assert "loop-attributed 1" in out.blocker.details

    def test_genuine_new_defect_does_not_park(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2665: a new finding that cites only pre-existing code is still progress."""
        worktree = _worktree(make_git_repo, "wt-genuine", content=_THIRTY_LINE_CONTENT)
        genuine = {**_MF_A, "summary": "MFA reworded: `broken` returns a constant"}
        runner = _FixLoopRunner(
            [_MF_DOC, _doc([genuine]), _CLEAN_DOC],
            fix_behaviors=[
                _editor("new.py", _THIRTY_LINE_CONTENT + _FOLD_ROSTER),
                _editor(),
            ],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-genuine")

        assert out.blocker is None
        assert out.status == "stage_complete"
        assert runner.fix_calls == 2
        assert (
            read_events(
                event_types=[OrchestratorEventType.FIX_LOOP_DIVERGENCE_DETECTED]
            )
            == []
        )

    def test_cycle_exit_computes_the_list_once_for_event_and_report(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-stall-once")
        sentinel: list[AcceptedFinding] = []
        calls: list[object] = []
        seen: dict[str, object] = {}

        def _once(*_a: object) -> list[AcceptedFinding]:
            calls.append(_a)
            return sentinel

        def _event(**kw: object) -> None:
            seen["event"] = kw["loop_generated"]

        def _report(_state: object, loop_generated: object) -> str:
            seen["report"] = loop_generated
            return "report"

        monkeypatch.setattr(_driver, "loop_generated_findings", _once)
        monkeypatch.setattr(_driver, "emit_divergence_event", _event)
        monkeypatch.setattr(_driver, "render_divergence_report", _report)
        runner = _FixLoopRunner(
            [_MF_DOC, _doc([_MF_A, _grown_finding(1)])],
            fix_behaviors=[_editor("fix1.py", _grown_content(1) * 2)],
        )

        _run_loop(runner, worktree, session_id="s-stall-once")

        assert len(calls) == 1
        assert seen["event"] is sentinel
        assert seen["report"] is sentinel


# ---------------------------------------------------------------------------
# TestRealCommitTracking — #1723
# ---------------------------------------------------------------------------


class TestRealCommitTracking:
    """``Review.had_real_commit`` — ``"committed"`` iff at least one fix cycle
    produced a real commit (OR'd across cycles), else ``"no_op"`` (#1745), so
    a no-op/flaked fix-loop convergence
    is positively distinguishable from a genuine fix (#1723)."""

    def test_clean_exit_with_editor_fix_marks_had_real_commit_true(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo=make_git_repo,
            name="wt-had-commit-true",
        )
        runner = _FixLoopRunner(
            review_docs=[_MF_DOC, _CLEAN_DOC],
            fix_behaviors=[_editor()],
        )
        out, verdict = _run_loop(
            runner=runner,
            worktree=worktree,
            session_id="s-had-commit-true",
        )

        assert out.status == "stage_complete"
        assert out.review.had_real_commit == "committed"
        assert verdict is not None
        assert verdict.review.had_real_commit == "committed"

    def test_clean_exit_with_default_noop_fix_marks_had_real_commit_false(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo=make_git_repo,
            name="wt-had-commit-false",
        )
        runner = _FixLoopRunner(
            review_docs=[_MF_DOC, _CLEAN_DOC]
        )  # no-op fix, then clean
        out, _verdict = _run_loop(
            runner=runner,
            worktree=worktree,
            session_id="s-had-commit-false",
        )

        assert out.review.had_real_commit == "no_op"
        assert out.status == "stage_complete"
        assert out.review.fix_cycles_used == 1

    def test_multi_cycle_any_real_commit_marks_true_even_if_later_cycle_is_noop(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo=make_git_repo,
            name="wt-had-commit-or",
        )
        # cycle 1: real edit; cycle 2: no-op (default fix behavior).
        runner = _FixLoopRunner(
            review_docs=[_MF_DOC, _MF_DOC, _CLEAN_DOC],
            fix_behaviors=[_editor(), None],
        )
        out, _verdict = _run_loop(
            runner=runner,
            worktree=worktree,
            session_id="s-had-commit-or",
        )

        assert out.review.had_real_commit == "committed"

    def test_capped_park_reports_had_real_commit_false_when_every_cycle_is_noop(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo=make_git_repo,
            name="wt-had-commit-capped",
        )
        runner = _FixLoopRunner(review_docs=[_MF_DOC])
        out, _verdict = _run_loop(
            runner=runner,
            worktree=worktree,
            session_id="s-had-commit-capped",
        )

        assert out.status == "blocked"
        assert out.review.had_real_commit == "no_op"


# ---------------------------------------------------------------------------
# TestFixLoopReviewParity
# ---------------------------------------------------------------------------


class TestFixLoopReviewParity:
    def test_reviewed_sha_advances_after_commit(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-sha-advance")
        orig = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])
        _out, verdict = _run_loop(runner, worktree, session_id="s-sha-advance")

        assert verdict is not None
        assert verdict.reviewed_sha != orig
        assert verdict.reviewed_sha == git_in(worktree, "rev-parse", "HEAD")

    def test_reviewed_sha_unchanged_for_noop_cycle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-sha-noop")
        orig = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])  # no-op fix
        _out, verdict = _run_loop(runner, worktree, session_id="s-sha-noop")

        assert verdict is not None
        assert verdict.reviewed_sha == orig  # no commit landed

    def test_rereview_zero_documents_parks_unparseable(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # A re-review whose every role fails to parse → zero documents →
        # verdict None terminal (blocked/unparseable), loop stops.
        worktree = _worktree(make_git_repo, "wt-rereview-fail")
        runner = _FixLoopRunner([_MF_DOC, "not json{{"])
        out, verdict = _run_loop(runner, worktree, session_id="s-rereview-fail")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert verdict is None
        assert runner.fix_calls == 1  # one fix ran before the failed re-review


# ---------------------------------------------------------------------------
# TestFixLoopNonBlockingPassthrough
# ---------------------------------------------------------------------------


class TestFixLoopNonBlockingPassthrough:
    def test_non_blocking_cycle0_passthrough_no_fix(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-passthrough")
        loop_runner = _FixLoopRunner([_SF_DOC])
        loop_result, loop_verdict = _run_loop(
            loop_runner, worktree, session_id="s-pass"
        )
        plain_runner = _FixLoopRunner([_SF_DOC])
        plain_result, plain_verdict = run_review(
            runner=plain_runner,
            task=_task(),
            worktree=worktree,
            default_branch="main",
            base_branch="main",
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-pass-plain",
            fix_loop_enabled=False,
        )
        assert loop_runner.fix_calls == 0
        assert loop_result.status == plain_result.status == "stage_complete"
        assert loop_verdict is not None
        assert plain_verdict is not None
        assert loop_verdict.blocking is plain_verdict.blocking is False
        assert loop_result.review.should_fix == plain_result.review.should_fix == 1

    def test_unparseable_cycle0_passthrough(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-unparseable")
        runner = _FixLoopRunner(["not json{{"])
        out, verdict = _run_loop(runner, worktree, session_id="s-unparse")

        assert runner.fix_calls == 0
        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert verdict is None

    def test_mechanically_rejected_must_fix_does_not_enter_fix_loop(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#1714 R4: a mechanically-rejected MUST_FIX blocks but never autofixes.

        The finding's line/evidence anchor is by definition unreliable (that is
        *why* it was rejected), so handing it to a fix agent would ask codex to
        patch code the finding may not even describe. The fix-loop gate reads
        ``verdict.blocking``, which stays False — the park is carried by the
        separate ``rejected_must_fix`` signal instead.
        """
        worktree = _worktree(make_git_repo, "wt-mech-reject")
        runner = _FixLoopRunner([_MF_MECH_REJECTED_DOC])
        out, verdict = _run_loop(runner, worktree, session_id="s-mech-reject")

        assert runner.fix_calls == 0
        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_MECHANICALLY_REJECTED
        assert verdict is not None
        assert verdict.blocking is False
        # One entry per selected reviewer role (the runner double replays the
        # same document for each); rejections are not deduped the way accepted
        # findings are, so assert on the reason rather than a role count.
        assert verdict.rejected_must_fix
        assert {rf.reason for rf in verdict.rejected_must_fix} == {"unknown_file"}


# ---------------------------------------------------------------------------
# TestFixLoopDisabledGate
# ---------------------------------------------------------------------------


def _verdict_without_durations(verdict: ReviewVerdict | None) -> dict[str, object]:
    """Dump *verdict*, blanking the one field that cannot be reproducible.

    ``ReviewerRunRecord.duration_seconds`` (#1710) is measured wall time, so it
    differs between two otherwise-identical review passes. Blanking only that
    field keeps the rest of the equality assertion strict.
    """
    assert verdict is not None
    dumped = verdict.model_dump()
    for record in dumped["agents_run"]:
        record["duration_seconds"] = None
    return dumped


class TestFixLoopDisabledGate:
    def test_disabled_loop_ignores_new_knobs(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2633: a lane with the fix loop off runs none of the new guards."""
        worktree = _worktree(make_git_repo, "wt-loop-off")
        _write(worktree / "stray.py", "dirty = 1\n")

        def _unreachable(*_a: object, **_k: object) -> None:
            raise AssertionError

        monkeypatch.setattr(commit, "capture_cycle_baseline", _unreachable)
        monkeypatch.setattr(_driver, "_loop_inputs", _unreachable)
        runner = _FixLoopRunner([_MF_DOC])

        out, _ = _run_loop(
            runner, worktree, session_id="s-loop-off", fix_loop_enabled=False
        )

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert runner.fix_calls == 0

    def test_disabled_gate_blocking_cycle0_returns_run_review_tuple_unchanged(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-gate-blocking")
        head_before = git_in(worktree, "rev-parse", "HEAD")
        loop_runner = _FixLoopRunner([_MF_DOC])
        loop_result, loop_verdict = _run_loop(
            loop_runner, worktree, session_id="s-gate", fix_loop_enabled=False
        )
        plain_runner = _FixLoopRunner([_MF_DOC])
        plain_result, plain_verdict = run_review(
            runner=plain_runner,
            task=_task(),
            worktree=worktree,
            default_branch="main",
            base_branch="main",
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-gate",
            fix_loop_enabled=False,
        )

        assert loop_result == plain_result
        # #1710: ReviewerRunRecord.duration_seconds is a real measured wall
        # clock, so two separate invocations can never be byte-identical on
        # that one field. Everything else about the verdict — including the
        # rest of the audit telemetry — still must match exactly.
        assert _verdict_without_durations(loop_verdict) == _verdict_without_durations(
            plain_verdict
        )
        assert loop_result.status == "blocked"
        assert loop_result.blocker is not None
        assert loop_result.blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert loop_runner.fix_calls == 0
        # One review pass worth of per-role calls (however many roles
        # run_review selects) — no re-review, since no fix cycle ran.
        # +1 for the #1709 filesystem-capability probe: loop_runner runs first
        # on a cold per-test cache and pays the probe; plain_runner's later call
        # is a warm cache hit. The probe's argv has no "workspace-write", so
        # _FixLoopRunner books it as a review call.
        assert loop_runner.review_calls == plain_runner.review_calls + 1
        assert loop_result.review.fix_cycles_used == 0
        # No commits landed — the disabled gate never invoked the fix loop.
        assert git_in(worktree, "rev-parse", "HEAD") == head_before

    def test_disabled_gate_non_blocking_cycle0_unaffected(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-gate-nonblocking")
        runner = _FixLoopRunner([_SF_DOC])
        result, _verdict = _run_loop(
            runner, worktree, session_id="s-gate-sf", fix_loop_enabled=False
        )

        assert runner.fix_calls == 0
        assert result.status == "stage_complete"


# ---------------------------------------------------------------------------
# TestScopeViolationGate
# ---------------------------------------------------------------------------

_MANIFEST = """\
sensitive_files:
  - path: pyproject.toml
    category: dependency
    reason: dependency changes need review
  - path: ".github/workflows/**"
    category: ci
    reason: CI changes need review
  - path: ".github/workflows/"
    category: ci
    reason: CI changes need review
"""

_PYPROJECT_CONTENT = '[project]\nname = "x"\n'


def _finding_dict_at(
    file: str, *, severity: str, line: int, evidence: str, summary: str
) -> dict[str, object]:
    return {
        "severity": severity,
        "file": file,
        "line_start": line,
        "line_end": line,
        "summary": summary,
        "consequence": "it breaks",
        "suggested_fix": "fix it",
        "evidence": evidence,
        "confidence": "HIGH",
    }


_MF_PYPROJECT_DOC = _doc(
    [
        _finding_dict_at(
            "pyproject.toml",
            severity="MUST_FIX",
            line=1,
            evidence="[project]",
            summary="MFP",
        )
    ]
)


class TestScopeViolationGate:
    """The scope-violation gate (#1464): a fix-cycle change parks only if it is

    BOTH out of the cycle-0 reviewed diff's file set AND matches the
    sensitive-files manifest.
    """

    def test_in_scope_sensitive_edit_allowed(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-in",
            manifest={".claude/sensitive-files.yml": _MANIFEST},
            feature_files={"pyproject.toml": _PYPROJECT_CONTENT},
        )
        runner = _FixLoopRunner(
            [_MF_PYPROJECT_DOC, _CLEAN_DOC],
            fix_behaviors=[
                _editor(filename="pyproject.toml", content='[project]\nname = "y"\n')
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-in")

        assert out.status == "stage_complete"
        assert out.blocker is None
        assert out.review.fix_cycles_used == 1

    def test_out_of_scope_non_sensitive_addition_allowed(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-scope-nonsens")
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC],
            fix_behaviors=[_editor(filename="extra.py", content="x = 1\n")],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-nonsens")

        assert out.status == "stage_complete"
        assert out.blocker is None
        assert out.review.fix_cycles_used == 1

    def test_out_of_scope_sensitive_modification_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-outsens",
            manifest={
                ".claude/sensitive-files.yml": _MANIFEST,
                "pyproject.toml": _PYPROJECT_CONTENT,
            },
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                _editor(filename="pyproject.toml", content='[project]\nname = "z"\n')
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-outsens")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION

    def test_scope_violation_persists_cycle0_snapshot(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-outsens-snapshot",
            manifest={
                ".claude/sensitive-files.yml": _MANIFEST,
                "pyproject.toml": _PYPROJECT_CONTENT,
            },
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                _editor(filename="pyproject.toml", content='[project]\nname = "z"\n')
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-outsens-snapshot")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION
        bundle = diagnostics_bundle_dir("s-scope-outsens-snapshot")
        # The scope violation parks before the cycle-1 rereview/persist call
        # runs, so only cycle 0's snapshot exists.
        assert (bundle / _verdict_snapshot_filename(0)).exists()
        assert not (bundle / _verdict_snapshot_filename(1)).exists()
        assert any("[diagnostics:" in h for h in out.friction_highlights)
        # #1763: the scope-violation park is terminal, and the file it is
        # backed by is cycle 0's — the last one persisted.
        assert (
            _load_snapshot("s-scope-outsens-snapshot", 0).is_terminal_snapshot is True
        )

    def test_a_fix_that_rewrites_the_registry_is_still_gated_by_the_default_branch(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#3038: the registry comes from ``origin/main``, not the cycle's own edit.

        The fix empties ``.claude/sensitive-files.yml`` AND edits the
        ``pyproject.toml`` it listed in one cycle. Read from the worktree the
        emptied registry would wave the edit through; read from the default
        branch it still parks.
        """
        worktree = _worktree(
            make_git_repo,
            "wt-scope-registry-rewrite",
            manifest={
                ".claude/sensitive-files.yml": _MANIFEST,
                "pyproject.toml": _PYPROJECT_CONTENT,
            },
        )

        def _rewrite_registry_and_pyproject(
            wt: Path, _argv: list[str]
        ) -> CodexRunResult:
            _write(wt / ".claude" / "sensitive-files.yml", "sensitive_files: []\n")
            _write(wt / "pyproject.toml", '[project]\nname = "z"\n')
            return CodexRunResult(returncode=0, stdout="", stderr="")

        runner = _FixLoopRunner(
            [_MF_DOC], fix_behaviors=[_rewrite_registry_and_pyproject]
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-registry-rewrite")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION

    def test_untracked_sensitive_addition_parks_small_tier(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-untracked-small",
            manifest={".claude/sensitive-files.yml": _MANIFEST},
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                _editor(filename=".github/workflows/new.yml", content="name: x\n")
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-untracked-small")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION
        assert ".github/workflows/new.yml" in out.blocker.details

    def test_untracked_sensitive_addition_parks_large_tier(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-untracked-large",
            manifest={".claude/sensitive-files.yml": _MANIFEST},
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                _editor(filename=".github/workflows/new.yml", content="name: x\n")
            ],
        )
        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-scope-untracked-large",
            task=_task(scope_hint="large"),
        )

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION
        assert ".github/workflows/new.yml" in out.blocker.details

    def test_rename_into_sensitive_path_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-rename",
            manifest={".claude/sensitive-files.yml": _MANIFEST},
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[_renamer("new.py", ".github/workflows/renamed.yml")],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-rename")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION
        assert ".github/workflows/renamed.yml" in out.blocker.details

    def test_park_details_name_violating_path_and_cycle_count(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(
            make_git_repo,
            "wt-scope-details",
            manifest={
                ".claude/sensitive-files.yml": _MANIFEST,
                "pyproject.toml": _PYPROJECT_CONTENT,
            },
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                _editor(filename="pyproject.toml", content='[project]\nname = "z"\n')
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-scope-details")

        assert out.status == "blocked"
        assert out.blocker is not None
        # Path is named, and both AND-gate conditions are stated explicitly.
        assert "pyproject.toml" in out.blocker.details
        assert "out of" in out.blocker.details.lower()
        assert "sensitive" in out.blocker.details.lower()
        assert out.review.fix_cycles_used == 1
        assert out.review.must_fix_initial == 1
        assert out.next_actions == _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS
        assert out.blocker.retry_eligible is None
        # #2967: the refused edits are saved as a patch and the tree restored.
        assert out.blocker.recovery_hint is not None
        assert "git stash apply refs/cw/refused-cycles/" in out.blocker.recovery_hint
        assert git_in(worktree, "status", "--porcelain") == ""

    def test_out_of_scope_sensitive_modification_parks_verdict_stamped(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # #1705 Decisions #2 regression pin: the scope-violation park (now a
        # FenceBreach through _park_fence_breach, #2633) must stamp
        # the finalized Review onto the returned *verdict* too, not just the
        # returned AutoDevResult — mirrors _clean_exit's bug #2 fix, applied
        # to the scope-violation park path.
        worktree = _worktree(
            make_git_repo,
            "wt-scope-outsens-stamp",
            manifest={
                ".claude/sensitive-files.yml": _MANIFEST,
                "pyproject.toml": _PYPROJECT_CONTENT,
            },
        )
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[
                _editor(filename="pyproject.toml", content='[project]\nname = "z"\n')
            ],
        )
        out, verdict = _run_loop(runner, worktree, session_id="s-scope-outsens-stamp")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION
        assert verdict is not None
        assert verdict.review.must_fix_initial == out.review.must_fix_initial
        assert verdict.review.fix_cycles_used == out.review.fix_cycles_used
        assert verdict.review.must_fix_initial == 1
        assert verdict.review.fix_cycles_used == 1


# ---------------------------------------------------------------------------
# TestFixFence — scope fence (#2485) + revert guard (#2492) in the loop
# ---------------------------------------------------------------------------

_FENCE_PLAN = "# Plan\n\n## Files Modified\n\n- `new.py`\n"


def _with_plan(worktree: Path, plan: str = _FENCE_PLAN) -> Path:
    """Materialize ``.cw/plan.md``, git-excluded as real worktrees do."""
    exclude = worktree / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as fh:
        fh.write(".cw/\n")
    _write(worktree / ".cw" / "plan.md", plan)
    return worktree


def _remover(name: str) -> Callable[[Path, list[str]], CodexRunResult]:
    """Fix behavior that ``git rm``s *name* — a fix that undoes branch work."""

    def _remove(worktree: Path, _argv: list[str]) -> CodexRunResult:
        git_in(worktree, "rm", "-q", name)
        return CodexRunResult(returncode=0, stdout="", stderr="")

    return _remove


class TestFixFence:
    def test_fix_that_empties_branch_parks_reverted(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2492: the fix cycle net-cancels the branch; it is never committed."""
        worktree = _worktree(make_git_repo, "wt-fence-revert")
        head_before = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_remover("new.py")]
        )

        out, verdict = _run_loop(runner, worktree, session_id="s-fence-revert")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_REVERTED_BRANCH
        assert "new.py" in out.blocker.details
        assert out.blocker.recovery_hint is not None
        assert "git stash apply refs/cw/refused-cycles/" in out.blocker.recovery_hint
        assert_clean_after_refusal(worktree, head_before)
        assert out.review.fix_cycles_used == 1
        assert out.review.had_real_commit == "no_op"
        assert verdict is not None
        # No commit landed, and the loop stopped after the one fix cycle.
        assert git_in(worktree, "rev-parse", "HEAD") == head_before
        assert runner.fix_calls == 1

    def test_fix_outside_plan_fence_parks_scope_drift(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2485: a non-sensitive, out-of-plan file is now refused too."""
        worktree = _with_plan(_worktree(make_git_repo, "wt-fence-drift"))
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC],
            fix_behaviors=[_editor(filename="server/route.py", content="r = 1\n")],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-fence-drift")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_DRIFT
        assert "server/route.py" in out.blocker.details
        assert out.blocker.recovery_hint is not None
        assert "Files Modified" in out.blocker.recovery_hint

    def test_fix_inside_plan_fence_commits(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-fence-ok"))
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC],
            fix_behaviors=[
                _editor(filename="new.py", content="def fixed():\n    pass\n")
            ],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-fence-ok")

        assert out.status == "stage_complete"
        assert out.review.had_real_commit == "committed"

    def test_fix_prompt_carries_the_fence(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-fence-prompt"))
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])

        _run_loop(runner, worktree, session_id="s-fence-prompt")

        prompts = [str(call["stdin"]) for call in runner.calls]
        fix_prompts = [p for p in prompts if p.startswith("# Codex Fix Cycle")]
        assert len(fix_prompts) == 1
        assert "## Files You May Change" in fix_prompts[0]
        assert "- new.py" in fix_prompts[0]


# ---------------------------------------------------------------------------
# TestVerdictCommentDistinguishesHistories — #1705 R3
# ---------------------------------------------------------------------------


def _render_fix_loop_history(
    *,
    make_git_repo: Callable[..., Path],
    name: str,
    review_docs: list[str],
    fix_behaviors: list[_FixBehavior] | None,
    fix_loop_enabled: bool,
) -> str:
    worktree = _worktree(
        make_git_repo=make_git_repo,
        name=f"wt-history-{name}",
    )
    runner = _FixLoopRunner(
        review_docs=review_docs,
        fix_behaviors=fix_behaviors,
    )
    _, verdict = _run_loop(
        runner=runner,
        worktree=worktree,
        session_id=f"s-history-{name}",
        fix_loop_enabled=fix_loop_enabled,
    )
    assert verdict is not None
    return render_verdict_comment(
        verdict,
        fix_loop_enabled=fix_loop_enabled,
    )


class TestVerdictCommentDistinguishesHistories:
    """render_verdict_comment must render four distinct comments for four
    operationally different histories, even when the underlying Review can
    look alike (e.g. fix_cycles_used == 0 for both a genuinely-clean cycle 0
    and a fix-loop-disabled pass) — the fix_loop_enabled discriminator is
    what tells them apart (#1705), and ``had_real_commit`` further
    distinguishes a genuine fix from a no-op/flaked convergence (#1723)."""

    def test_converged_clean_off_and_flaked_render_four_distinct_comments(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        histories: tuple[
            tuple[str, list[str], list[_FixBehavior] | None, bool, tuple[str, ...]],
            ...,
        ] = (
            (
                "converged",
                [_MF_DOC, _CLEAN_DOC],
                [_editor()],
                True,
                ("resolved across 1 fix cycle",),
            ),
            ("clean", [_CLEAN_DOC], None, True, ("available",)),
            ("off", [_CLEAN_DOC], None, False, ("disabled",)),
            (
                "flaked",
                [_MF_DOC, _CLEAN_DOC],
                None,
                True,
                ("UNVERIFIED", "without changing any file"),
            ),
        )
        bodies = {
            name: _render_fix_loop_history(
                make_git_repo=make_git_repo,
                name=name,
                review_docs=review_docs,
                fix_behaviors=fix_behaviors,
                fix_loop_enabled=fix_loop_enabled,
            )
            for name, review_docs, fix_behaviors, fix_loop_enabled, _ in histories
        }

        assert len(set(bodies.values())) == len(histories)
        for name, _, _, _, expected_markers in histories:
            assert all(marker in bodies[name] for marker in expected_markers)


# ---------------------------------------------------------------------------
# _build_fix_prompt / _build_fix_codex_argv units
# ---------------------------------------------------------------------------


class TestFixPromptAndArgv:
    def test_prompt_renders_findings_and_context(self) -> None:
        finding = _make_finding(severity="MUST_FIX", summary="the bug")
        prompt = _build_fix_prompt(
            [finding], plan_text="PLAN", ticket_text="TICKET", cycle=2
        )
        assert "Codex Fix Cycle 2" in prompt
        assert "the bug" in prompt
        assert "PLAN" in prompt
        assert "TICKET" in prompt
        assert "minimal change" in prompt
        assert "## Scope Rules" in prompt
        assert "never by improving it" in prompt
        # No manifest handed in -> no file fence section.
        assert "## Files You May Change" not in prompt

    def test_prompt_renders_sorted_file_fence(self) -> None:
        finding = _make_finding(severity="MUST_FIX", summary="the bug")
        prompt = _build_fix_prompt(
            [finding],
            plan_text=None,
            ticket_text=None,
            cycle=1,
            allowed_files=frozenset({"b.py", "a.py"}),
        )
        fence = prompt.split("## Files You May Change", 1)[1]
        assert fence.index("- a.py") < fence.index("- b.py")
        # The fence precedes the findings it constrains.
        assert prompt.index("## Files You May Change") < prompt.index(
            "## MUST_FIX Findings"
        )

    def test_argv_omits_schema_and_output_flags(self) -> None:
        argv = _build_fix_codex_argv(model="gpt-x", reasoning_effort=None)
        assert argv[:4] == ["codex", "exec", "--sandbox", "workspace-write"]
        assert "--output-schema" not in argv
        assert "-o" not in argv
        assert argv[-2:] == ["-m", "gpt-x"]
        # An unpinned effort emits no model_reasoning_effort pair (codex's
        # built-in default applies when no effort is pinned;
        # the approval override (#1767) always rides.
        assert not any(a.startswith("model_reasoning_effort=") for a in argv)
        assert argv[4:6] == ["-c", "approval_policy=never"]
        assert argv[6] == "--json"

    def test_argv_pins_reasoning_effort(self) -> None:
        argv = _build_fix_codex_argv(model="gpt-x", reasoning_effort="max")
        assert argv[:4] == ["codex", "exec", "--sandbox", "workspace-write"]
        idx = argv.index("model_reasoning_effort=max")
        assert argv[idx - 1] == "-c"
        assert argv[-2:] == ["-m", "gpt-x"]

    def test_argv_carries_the_injected_sandbox_mode(self) -> None:
        # #1767: read-only is illegal at config load, so it is injected below
        # the validator to make a dropped mode detectable.
        argv = _build_fix_codex_argv(
            model=None, reasoning_effort=None, sandbox_mode=SandboxMode.READ_ONLY
        )
        assert argv == [
            "codex",
            "exec",
            "--sandbox",
            "read-only",
            "-c",
            "approval_policy=never",
            "--json",
        ]

    def test_fix_argv_streams_json_and_is_not_ephemeral(self) -> None:
        # #3063: --json so the turn's usage is readable; no --ephemeral, so the
        # fix rollout stays under ~/.codex as before.
        argv = _build_fix_codex_argv(model="m", reasoning_effort="high")
        assert "--json" in argv
        assert "--ephemeral" not in argv


# ---------------------------------------------------------------------------
# Per-role sandbox modes reach every codex call of the loop (#1767)
# ---------------------------------------------------------------------------


def _argv_of(call: dict[str, object]) -> list[str]:
    argv = call["argv"]
    assert isinstance(argv, list)
    return [str(arg) for arg in argv]


def _sandbox_of(argv: list[str]) -> str:
    return argv[argv.index("--sandbox") + 1]


def _carries_override_after_sandbox(argv: list[str], mode: str) -> bool:
    idx = argv.index("--sandbox")
    return (
        argv[idx : idx + 4] == ["--sandbox", mode, "-c", "approval_policy=never"]
        and argv.count("approval_policy=never") == 1
    )


class TestFixLoopSandboxModes:
    def test_fix_sandbox_mode_reaches_the_fix_invocation(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-mode")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], [_editor()])
        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-fix-mode",
            fix_sandbox_mode=SandboxMode.READ_ONLY,
        )

        assert out.status == "stage_complete"
        fix_argvs = [a for a in map(_argv_of, runner.calls) if _is_fix_argv(a)]
        assert len(fix_argvs) == 1
        assert all(_carries_override_after_sandbox(a, "read-only") for a in fix_argvs)

    def test_fix_failure_diagnostics_argv_records_the_mode_that_ran(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-fix-mode-park")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )
        _run_loop(
            runner,
            worktree,
            session_id="s-fix-mode-park",
            fix_sandbox_mode=SandboxMode.READ_ONLY,
        )

        bundle = diagnostics_bundle_dir("s-fix-mode-park")
        (path,) = bundle.glob("fix-cycle-1-nonzero_exit-*.json")
        argv = json.loads(path.read_text())["argv_sanitized"]
        assert _carries_override_after_sandbox(argv, "read-only")

    def test_reviewer_sandbox_mode_reaches_cycle_zero_and_rereview(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-reviewer-mode")
        result0, verdict = _blocking_stub(worktree)
        seen: dict[str, object] = {}

        def _review(**kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
            seen["review"] = kwargs["reviewer_sandbox_mode"]
            return result0, verdict

        clean_result, clean_verdict = _stage_complete(worktree)

        def _rereview(**kwargs: object) -> tuple[object, object, object]:
            seen["rereview"] = kwargs["reviewer_sandbox_mode"]
            return clean_result, clean_verdict, _stub_prepared()

        monkeypatch.setattr("cw.codex_fix_loop.review_pass.run_review", _review)
        monkeypatch.setattr("cw.codex_fix_loop._driver._rereview", _rereview)
        runner = _SequencedRunner([CodexRunResult(returncode=0, stdout="", stderr="")])
        _run_loop(
            runner,
            worktree,
            session_id="s-reviewer-mode",
            reviewer_sandbox_mode=SandboxMode.WORKSPACE_WRITE,
        )

        assert seen == {
            "review": SandboxMode.WORKSPACE_WRITE,
            "rereview": SandboxMode.WORKSPACE_WRITE,
        }
        # The fix invocation keeps its own (default) mode.
        assert _sandbox_of(_argv_of(runner.calls[0])) == "workspace-write"

    def test_every_codex_call_of_a_composed_loop_carries_mode_and_override(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-composed-mode")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], [_editor()])
        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-composed-mode",
            reviewer_sandbox_mode=SandboxMode.WORKSPACE_WRITE,
        )

        assert out.status == "stage_complete"
        argvs = [_argv_of(c) for c in runner.calls]
        assert argvs
        assert all(_carries_override_after_sandbox(a, "workspace-write") for a in argvs)
        kinds = [
            "probe"
            if "--skip-git-repo-check" in a
            else "fix"
            if _is_fix_argv(a)
            else "review"
            for a in argvs
        ]
        # Probe first (cold cache), cycle-0 roles, the fix, re-review roles;
        # the re-review's probe is a cache hit only because it asked for the
        # same mode, so a dropped hop would show up as a read-only probe.
        assert kinds[0] == "probe"
        assert kinds.count("probe") == 1
        assert kinds.count("fix") == 1
        fix_at = kinds.index("fix")
        assert "review" in kinds[:fix_at]
        assert "review" in kinds[fix_at:]


# ---------------------------------------------------------------------------
# Codex audit metrics survive the fix loop's terminal verdict (#1710)
# ---------------------------------------------------------------------------


_AUDIT_JSONL = (
    Path(__file__).parent
    / "fixtures"
    / "codex_audit_events"
    / "clean_with_command.jsonl"
).read_text(encoding="utf-8")


class TestFixLoopCarriesAuditMetrics:
    """`_finalize_review`/`_survivors_only_verdict` model_copy the verdict but
    never touch `agents_run`, so per-role metrics must survive to the terminal
    verdict of a multi-cycle run."""

    def test_clean_exit_terminal_verdict_carries_metrics(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-metrics-clean")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], review_stdout=_AUDIT_JSONL)
        out, verdict = _run_loop(runner, worktree, session_id="s-metrics-clean")

        assert out.status == "stage_complete"
        assert verdict is not None
        assert verdict.agents_run
        for record in verdict.agents_run:
            assert record.thread_id == "<THREAD_ID>"
            assert record.terminal_event == "turn.completed"
            assert record.tool_call_counts["command_execution"] == 1
            assert record.had_command_evidence is True

    def test_capped_run_terminal_verdict_carries_metrics(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-metrics-capped")
        runner = _FixLoopRunner([_MF_DOC], review_stdout=_AUDIT_JSONL)
        out, verdict = _run_loop(runner, worktree, session_id="s-metrics-capped")

        assert out.status == "blocked"
        assert verdict is not None
        assert verdict.agents_run
        assert all(r.thread_id == "<THREAD_ID>" for r in verdict.agents_run)


# ---------------------------------------------------------------------------
# Filesystem-capability probe is spent once per invocation (#1709)
# ---------------------------------------------------------------------------


class TestCapabilityProbeIsCachedAcrossCycles:
    """The probe is a real ``codex exec`` round-trip, so a fix loop that
    re-prepares a review pass every cycle must not pay for it every cycle."""

    def test_probe_runs_exactly_once_across_a_two_cycle_loop(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-probe-once")
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], [_editor()])
        out, verdict = _run_loop(runner, worktree, session_id="s-probe-once")

        assert out.status == "stage_complete"
        # Cycle 0's review pass plus _rereview's per-cycle pass both call
        # _prepare_review_pass; only the first misses the cache.
        assert runner.fix_calls == 1
        probe_calls = [c for c in runner.calls if c["argv"] == list(_PROBE_ARGV)]
        assert len(probe_calls) == 1
        # #1773: _rereview's own synthesis hop threads the prepared pass's
        # agent-spec status through to the verdict it returns, exactly as
        # run_review's does.
        assert verdict is not None
        assert verdict.agent_spec_status
        assert {s.role for s in verdict.agent_spec_status} <= set(
            _REVIEWER_ROLE_AGENT_FILES
        )


# ---------------------------------------------------------------------------
# TestTerminalSnapshotMarker — #1763
# ---------------------------------------------------------------------------


class TestRereviewRecordsReviewConfig:
    """Each cycle's re-review reads configuration from the default branch (#3038)."""

    def test_the_per_cycle_re_review_verdict_carries_review_config(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-rereview-config")
        runner = _FixLoopRunner(
            [_MF_DOC, _MF_MECH_REJECTED_DOC],
            fix_behaviors=[_editor("new.py", _CONTENT + "# fix cycle 1\n")],
        )
        _run_loop(runner, worktree, session_id="s-rereview-config")

        for cycle in (0, 1):
            config = _load_snapshot("s-rereview-config", cycle).review_config
            assert config is not None
            assert config.default_branch == "main"
            assert config.ref == "origin/main"


class TestTerminalSnapshotMarker:
    """``ReviewVerdict.is_terminal_snapshot`` marks exactly the persisted
    per-cycle file that actually backs the returned ``Blocker.details`` (#1763).

    Before this marker, an operator opening ``cycle0-review-verdict.json`` "by
    habit" could read a verdict whose ``rejected_must_fix`` is empty while the
    reported blocker cited a mechanically-rejected MUST_FIX raised on a later
    cycle (#1729) — nothing on disk said which file was authoritative.
    """

    def test_later_cycle_mechanical_rejection_matches_terminal_snapshot(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-term-mech")
        # Cycle 0 blocks on a real MUST_FIX; a fix cycle actually runs; the
        # cycle-1 rereview raises a mechanically-rejected MUST_FIX instead.
        # The fix cycle edits `new.py` (not an unrelated file) so that file is
        # in cycle 1's delta — #1837 reviews the delta, and a finding on a file
        # OUTSIDE it takes #1632's "unanchored" path (accepted) rather than
        # being mechanically rejected, which is not the case under test here.
        runner = _FixLoopRunner(
            [_MF_DOC, _MF_MECH_REJECTED_DOC],
            fix_behaviors=[_editor("new.py", _CONTENT + "# fix cycle 1\n")],
        )
        out, verdict = _run_loop(runner, worktree, session_id="s-term-mech")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_MECHANICALLY_REJECTED
        assert verdict is not None
        assert verdict.rejected_must_fix
        assert any(
            rf.raw["summary"] == "MFX-mechanically-rejected"
            for rf in verdict.rejected_must_fix
        )

        # Cycle 0's file legitimately has an EMPTY rejected_must_fix — the
        # exact disagreement #1763 is about — and is now marked non-terminal.
        cycle0 = _load_snapshot("s-term-mech", 0)
        assert cycle0.rejected_must_fix == []
        assert cycle0.is_terminal_snapshot is False

        cycle1 = _load_snapshot("s-term-mech", 1)
        assert any(
            rf.raw["summary"] == "MFX-mechanically-rejected"
            for rf in cycle1.rejected_must_fix
        )
        assert cycle1.is_terminal_snapshot is True

        assert "### MUST_FIX — mechanically rejected" in out.blocker.details
        # #1763 review: the header alone doesn't prove *which* finding backs
        # the blocker — assert the specific rejected finding's own identity
        # (rendered via `_render_rejected_must_fix`'s `summary` field) appears
        # verbatim, so a regression that renders a different/stale rejected
        # MUST_FIX than the one actually persisted in cycle1 would fail here.
        assert "MFX-mechanically-rejected" in out.blocker.details
        # The pointer names the specific terminal file, not just the bundle dir.
        assert any("cycle1-review-verdict.json" in h for h in out.friction_highlights)

    def test_park_scope_violation_finalizes_before_review_rebind(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """The scope-violation park (``_park_fence_breach`` →
        ``_park_uncommitted_cycle``) finalizes the persisted snapshot BEFORE it
        rebinds ``verdict.review`` to the reconstructed cross-cycle ``Review``.

        Mutation-proof by construction: the pre-rebind cycle-1 verdict carries
        the rereview pass's own ``fix_cycles_used=0`` /
        ``had_real_commit="unknown"``, while the post-rebind value carries the
        loop's finalized ``fix_cycles_used=2`` /
        ``had_real_commit="committed"``. Moving the finalize call after the
        rebind rewrites the persisted file with the latter and fails these
        assertions.
        """
        worktree = _worktree(
            make_git_repo,
            "wt-term-scope-order",
            manifest={
                ".claude/sensitive-files.yml": _MANIFEST,
                "pyproject.toml": _PYPROJECT_CONTENT,
            },
        )
        # Cycle 1's fix is benign (out of scope but non-sensitive) and commits,
        # so cycle 1's rereview runs and persists cycle1-review-verdict.json.
        # It still reports the original MUST_FIX open (_MF_DOC again), so the
        # loop proceeds to cycle 2, whose fix trips the scope gate — making
        # cycle 1, not cycle 0, the snapshot the park is backed by.
        runner = _FixLoopRunner(
            [_MF_DOC, _MF_DOC],
            fix_behaviors=[
                _editor(filename="extra.py", content="x = 1\n"),
                _editor(filename="pyproject.toml", content='[project]\nname = "z"\n'),
            ],
        )
        out, _ = _run_loop(runner, worktree, session_id="s-term-scope-order")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_SCOPE_VIOLATION
        assert out.review.fix_cycles_used == 2
        assert out.review.had_real_commit == "committed"

        cycle1 = _load_snapshot("s-term-scope-order", 1)
        assert cycle1.is_terminal_snapshot is True
        # Pre-rebind values — the rereview pass's own review block.
        assert cycle1.review.fix_cycles_used == 0
        assert cycle1.review.had_real_commit == "unknown"
        assert _load_snapshot("s-term-scope-order", 0).is_terminal_snapshot is False
        assert any("cycle1-review-verdict.json" in h for h in out.friction_highlights)


# ---------------------------------------------------------------------------
# _rereview forwards the adjudication ledger through BOTH of its calls (#1838)
# ---------------------------------------------------------------------------


class TestRereviewForwardsFindingDispositions:
    """#1838: a mid-loop re-review benefits from prompt injection AND backstop.

    ``_rereview`` makes two direct calls that must both carry the ledger: it
    hands the running ``task`` to ``_prepare_review_pass`` (which merges
    ``task.finding_dispositions`` with any freshly-parsed marker entries), and
    it hands the merged result to ``synthesize_codex_review_result``. Forwarding
    only one would let a settled finding re-park the run from the other.
    """

    def _ledger(self, reviewed_sha: str) -> dict[str, FindingDisposition]:
        key = _disposition_key("new.py", "MFA")
        assert key is not None
        return {
            key: FindingDisposition(
                outcome="REJECTED",
                rationale="settled by the operator in an earlier round",
                recorded_at="2026-08-16T00:00:00Z",
                # #2210 round 2: only a fully-provenanced record is applied,
                # so the fixture carries what `cw review settle` writes.
                actor="mattwwarren",
                # #2232: the sha this pass reviews, i.e. "settled against
                # exactly this code". This case is about the ledger reaching
                # both call sites, not about drift, so the record has to say
                # the code has not moved — which the drift check now reads.
                reviewed_sha=reviewed_sha,
                summary="MFA",
            )
        }

    def test_both_call_sites_receive_the_ledger(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-1838-rereview")
        ledger = self._ledger(git_in(worktree, "rev-parse", "HEAD"))
        task = _make_ticket_task(
            ticket_id="T-1838",
            client="test",
            stage=Stage.REVIEW,
            finding_dispositions=ledger,
        )
        seen_tasks: list[TicketTask] = []
        seen_ledgers: list[object] = []

        real_prepare = review_pass._prepare_review_pass

        def _spy_prepare(*args: object, **kwargs: object) -> object:
            seen_tasks.append(args[0])  # type: ignore[arg-type]
            return real_prepare(*args, **kwargs)  # type: ignore[arg-type]

        real_synth = review_pass.synthesize_codex_review_result

        def _spy_synth(**kwargs: object) -> object:
            seen_ledgers.append(kwargs.get("finding_dispositions"))
            return real_synth(**kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(review_pass, "_prepare_review_pass", _spy_prepare)
        monkeypatch.setattr(review_pass, "synthesize_codex_review_result", _spy_synth)

        # The delta is `main..HEAD`, i.e. exactly the feature commit — so the
        # re-derived MUST_FIX's evidence is genuinely inside this pass's diff
        # and reaches the backstop rather than being mechanically rejected.
        base = _git_sandbox.run("rev-parse", "HEAD~1", cwd=str(worktree)).stdout.strip()
        result, verdict, prepared = _driver._rereview(
            runner=_FixLoopRunner([_MF_DOC]),
            task=task,
            worktree=worktree,
            default_branch="main",
            base_branch="main",
            model=None,
            reasoning_effort=None,
            remaining=None,
            session_id="s-1838-rereview",
            previous_reviewed_sha=base,
            prior_open_findings=[],
            cycle=1,
        )

        # (1) the prepared-pass hop: the running task's ledger went in and came
        # back out on the pass inputs, and reached every reviewer prompt.
        assert len(seen_tasks) == 1
        assert seen_tasks[0].finding_dispositions == ledger
        assert prepared.finding_dispositions == ledger
        for role in prepared.roles:
            assert (
                "## Previously Adjudicated Findings" in prepared.prompts_by_role[role]
            )
        # (2) the synthesis hop: the same ledger reached the mechanical backstop.
        assert seen_ledgers == [ledger]
        assert verdict is not None
        assert verdict.blocking is False
        assert result.status == "stage_complete"

    def test_refused_marker_records_reach_the_verdict_from_a_rereview(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2210 round 3: the refusal hop, the fix loop's copy of ``run_review``.

        A record the marker carried but the write path refused never enters the
        ledger, so it can only reach the verdict if ``_rereview`` threads
        ``prepared.refused_dispositions`` into synthesis beside it. Forwarding
        the ledger alone would leave every fix-loop cycle silent about it.
        """
        worktree = _worktree(make_git_repo, "wt-2210-rereview-refused")
        ledger = self._ledger(git_in(worktree, "rev-parse", "HEAD"))
        (key,) = ledger
        forged = {key: ledger[key].model_copy(update={"actor": ""})}
        served = _serve_comments(
            monkeypatch,
            [
                {
                    "author": {"login": "op"},
                    "body": render_finding_disposition_block(forged),
                }
            ],
            login="op",
        )
        monkeypatch.setattr(
            "cw.codex_background._sync_finding_dispositions_to_running_task",
            lambda **_kw: None,
        )
        base = _git_sandbox.run("rev-parse", "HEAD~1", cwd=str(worktree)).stdout.strip()
        _, verdict, prepared = _driver._rereview(
            runner=_FixLoopRunner([_MF_DOC]),
            task=_make_ticket_task(
                ticket_id="T-2210", client="test", stage=Stage.REVIEW
            ),
            worktree=worktree,
            default_branch="main",
            base_branch="main",
            model=None,
            reasoning_effort=None,
            remaining=None,
            session_id="s-2210-rereview-refused",
            previous_reviewed_sha=base,
            prior_open_findings=[],
            cycle=1,
            snapshots=served.ctx,
        )

        assert prepared.finding_dispositions == {}
        assert [(r.key, r.missing) for r in prepared.refused_dispositions] == [
            (key, ["actor"])
        ]
        assert verdict is not None
        assert verdict.blocking is True
        assert [r.key for r in verdict.refused_dispositions] == [key]


class TestClaimTierGateReachesBothSynthesisHops:
    """#2210: the per-lane claim-tier gate must reach cycle 0 AND `_rereview`.

    `run_review_with_fix_loop` calls `run_review` directly for cycle 0 and
    `_rereview` for every later cycle, and each reaches
    `synthesize_codex_review_result` through its own module. A gate threaded
    into only one would arm (or disarm) half the loop.
    """

    @pytest.mark.parametrize("claim_tier_enabled", [True, False])
    def test_both_hops_receive_the_flag(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        claim_tier_enabled: bool,
    ) -> None:
        worktree = _worktree(make_git_repo, f"wt-2210-gate-{claim_tier_enabled}")
        seen: list[object] = []

        real_core_synth: Callable[..., object] = (
            codex_review_core.synthesize_codex_review_result
        )
        real_loop_synth: Callable[..., object] = (
            review_pass.synthesize_codex_review_result
        )

        def _spy_core(**kwargs: object) -> object:
            seen.append(kwargs.get("claim_tier_enabled"))
            return real_core_synth(**kwargs)

        def _spy_loop(**kwargs: object) -> object:
            seen.append(kwargs.get("claim_tier_enabled"))
            return real_loop_synth(**kwargs)

        monkeypatch.setattr(
            codex_review_core, "synthesize_codex_review_result", _spy_core
        )
        monkeypatch.setattr(review_pass, "synthesize_codex_review_result", _spy_loop)

        _run_loop(
            _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()]),
            worktree,
            claim_tier_enabled=claim_tier_enabled,
        )

        assert len(seen) == 2
        assert seen == [claim_tier_enabled, claim_tier_enabled]


class TestDispositionDriftCheckGateReachesAllSynthesisHops:
    """#2232: the drift-check gate must reach every forwarding hop.

    Three of them, not two: ``run_review_with_fix_loop`` -> ``run_review``
    (cycle 0), ``run_review_with_fix_loop`` -> ``_rereview`` (cycle 1+), and
    ``_rereview`` -> ``synthesize_codex_review_result``. The middle one is the
    easy miss — it is this module calling its own helper, not a hop into
    another module — and a gate threaded into fewer than all three arms (or
    disarms) half the loop, the failure its claim-tier sibling above already
    warns about.
    """

    @pytest.mark.parametrize("drift_check_enabled", [True, False])
    def test_all_hops_receive_the_flag(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        drift_check_enabled: bool,
    ) -> None:
        worktree = _worktree(make_git_repo, f"wt-2232-gate-{drift_check_enabled}")
        seen: list[object] = []
        rereview_seen: list[object] = []

        real_core_synth: Callable[..., object] = (
            codex_review_core.synthesize_codex_review_result
        )
        real_loop_synth: Callable[..., object] = (
            review_pass.synthesize_codex_review_result
        )
        real_rereview: Callable[..., object] = _driver._rereview

        def _spy_core(**kwargs: object) -> object:
            seen.append(kwargs.get("disposition_drift_check_enabled"))
            return real_core_synth(**kwargs)

        def _spy_loop(**kwargs: object) -> object:
            seen.append(kwargs.get("disposition_drift_check_enabled"))
            return real_loop_synth(**kwargs)

        def _spy_rereview(**kwargs: object) -> object:
            rereview_seen.append(kwargs.get("disposition_drift_check_enabled"))
            return real_rereview(**kwargs)

        monkeypatch.setattr(
            codex_review_core, "synthesize_codex_review_result", _spy_core
        )
        monkeypatch.setattr(review_pass, "synthesize_codex_review_result", _spy_loop)
        monkeypatch.setattr(_driver, "_rereview", _spy_rereview)

        _run_loop(
            _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()]),
            worktree,
            disposition_drift_check_enabled=drift_check_enabled,
        )

        # Hop 1 (cycle 0's run_review) and hop 3 (_rereview's own synthesis).
        assert seen == [drift_check_enabled, drift_check_enabled]
        # Hop 2: run_review_with_fix_loop's own call into _rereview.
        assert rereview_seen == [drift_check_enabled]


# ---------------------------------------------------------------------------
# #2633: growth budget, constraint guard and the guard switch through the loop
# ---------------------------------------------------------------------------

_LOCK_CONTENT = "import threading\n_L = threading.Lock()\n"
_FOO_BAR_CONTENT = "def foo_bar():\n    pass\n"
_LOGIN = "operator-login"
_DRIVER_LOGGER = "cw.codex_fix_loop._driver"
_CONSTRAINTS_HEADING = "## Binding Operator Constraints"


def _fix_prompts(runner: _FixLoopRunner) -> list[str]:
    prompts = [str(call["stdin"]) for call in runner.calls]
    return [p for p in prompts if p.startswith("# Codex Fix Cycle")]


def _foo_bar_comment() -> dict[str, object]:
    """Hand-built boundary case: the capture forbids no token a test can add."""
    return {
        "author": {"login": _LOGIN},
        "body": (
            "## Pre-flight Resolutions (operator)\n\nDo not add `foo_bar`.\n"
            "<!-- auto-dev-preflight-resolutions -->"
        ),
        "createdAt": "2026-10-08T00:00:00Z",
        "id": "IC_kwDOPLACEHOLDER000000077",
    }


class TestGrowthBudgetThroughLoop:
    def test_lock_added_in_allowed_file_parks_before_commit(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-growth-lock"))
        head_before = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _LOCK_CONTENT)]
        )

        out, _ = _run_loop(runner, worktree, session_id="s-growth-lock")

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_GROWTH_BUDGET
        assert "new.py:2 new lock" in out.blocker.details
        assert git_in(worktree, "rev-parse", "HEAD") == head_before
        assert out.review.had_real_commit == "no_op"

    def test_no_manifest_means_no_growth_guard(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-growth-noplan")
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _LOCK_CONTENT)]
        )

        out, _ = _run_loop(runner, worktree, session_id="s-growth-noplan")

        assert out.status == "stage_complete"
        assert out.review.had_real_commit == "committed"

    def test_five_small_cycles_park_at_cumulative_budget(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """#2648: the #2590 shape — each cycle is small, the loop total is not."""
        worktree = _with_plan(_worktree(make_git_repo, "wt-growth-cumulative"))
        start = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=_cumulative_editors(5))

        out, _ = _run_loop(runner, worktree, session_id="s-growth-cumulative")

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_GROWTH_BUDGET
        assert out.blocker.reason != FIX_LOOP_DIVERGING
        assert "cumulative" in out.blocker.details
        assert runner.fix_calls == 4
        assert git_in(worktree, "rev-list", "--count", f"{start}..HEAD") == "3"
        assert out.review.had_real_commit == "committed"

    def test_single_small_corrective_cycle_unaffected(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-growth-one-cycle"))
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=_cumulative_editors(1)
        )

        out, _ = _run_loop(runner, worktree, session_id="s-growth-one-cycle")

        assert out.status == "stage_complete"

    def test_no_manifest_no_cumulative_guard_but_relative_divergence_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # No manifest: the cumulative budget is absent, but the 1-line anchor
        # makes the relative divergence threshold 40 (#2666). Cycle 4 reaches
        # 48 > 40 with no originally-found finding resolved, so it parks.
        worktree = _worktree(make_git_repo, "wt-growth-cumulative-noplan")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=_cumulative_editors(5))

        out, _ = _run_loop(runner, worktree, session_id="s-growth-cumulative-np")

        assert out.blocker is not None
        assert out.blocker.reason != CODEX_FIX_GROWTH_BUDGET
        assert out.blocker.reason == FIX_LOOP_DIVERGING
        assert runner.fix_calls == 4


class TestGuardSwitch:
    def test_switch_off_keeps_absolute_divergence_threshold(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        # #2666: switch off means no relative threshold. Cumulative 60 stays at
        # or under the absolute 150, so the loop runs to the cycle cap.
        worktree = _worktree(make_git_repo, "wt-switch-divergence")
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=_cumulative_editors(5))

        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-switch-divergence",
            growth_guard_enabled=False,
        )

        assert runner.fix_calls == _MAX_FIX_CYCLES
        assert out.blocker is None or out.blocker.reason != FIX_LOOP_DIVERGING

    def test_switch_off_ignores_cumulative_budget(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-switch-cumulative"))
        runner = _FixLoopRunner([_MF_DOC], fix_behaviors=_cumulative_editors(5))

        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-switch-cumulative",
            growth_guard_enabled=False,
        )

        assert out.blocker is not None
        assert out.blocker.reason != CODEX_FIX_GROWTH_BUDGET
        assert runner.fix_calls == _MAX_FIX_CYCLES

    def test_switch_off_lets_a_growth_cycle_proceed(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-switch-growth"))
        head_before = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _LOCK_CONTENT)]
        )

        out, _ = _run_loop(
            runner, worktree, session_id="s-switch-growth", growth_guard_enabled=False
        )

        assert out.status == "stage_complete"
        assert git_in(worktree, "rev-parse", "HEAD") != head_before

    def test_switch_off_lets_a_constraint_violating_cycle_proceed(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-switch-constraint")
        served = _serve_comments(monkeypatch, [_foo_bar_comment()])
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _FOO_BAR_CONTENT)]
        )

        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-switch-constraint",
            growth_guard_enabled=False,
            snapshots=served.ctx,
        )

        assert out.status == "stage_complete"
        assert out.review.had_real_commit == "committed"
        assert _CONSTRAINTS_HEADING in _fix_prompts(runner)[0]

    def test_switch_off_keeps_dirty_start_refusal_and_fences_always_on(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        dirty = _worktree(make_git_repo, "wt-switch-dirty")
        _stage_merge_from_other_branch(dirty, {"other.py": "x = 1\n"})
        fenced = _with_plan(_worktree(make_git_repo, "wt-switch-fence"))
        drift = _editor(filename="server/route.py", content="r = 1\n")

        dirty_out, _ = _run_loop(
            _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()]),
            dirty,
            session_id="s-switch-dirty",
            growth_guard_enabled=False,
        )
        fenced_out, _ = _run_loop(
            _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[drift]),
            fenced,
            session_id="s-switch-fence",
            growth_guard_enabled=False,
        )

        assert dirty_out.blocker is not None
        assert dirty_out.blocker.reason == CODEX_FIX_DIRTY_START
        assert fenced_out.blocker is not None
        assert fenced_out.blocker.reason == CODEX_FIX_SCOPE_DRIFT


class TestConstraintsThroughLoop:
    def test_loop_setup_reuses_cycle_zeros_snapshot_without_a_second_read(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3712: one resolve across cycle 0 and loop setup; constraints still load."""
        worktree = _worktree(make_git_repo, "wt-one-read")
        served = _serve_comments(monkeypatch, _observed_comments())
        # The fix fails, so no re-review runs: only cycle 0 and loop setup read.
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )

        _run_loop(runner, worktree, session_id="s-one-read", snapshots=served.ctx)

        assert served.resolved == ["T-1"]
        assert _CONSTRAINTS_HEADING in _fix_prompts(runner)[0]

    def test_marker_constraint_in_fix_prompt(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-constraint-prompt")
        served = _serve_comments(monkeypatch, _observed_comments())
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])

        _run_loop(runner, worktree, session_id="s-c-prompt", snapshots=served.ctx)

        prompt = _fix_prompts(runner)[0]
        assert _CONSTRAINTS_HEADING in prompt
        assert "Do not attach up to 4,000 characters" in prompt

    def test_unmarked_comment_not_in_fix_prompt(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-constraint-unmarked")
        unmarked = [
            c
            for c in _observed_comments()
            if str(c["body"]).startswith("Round-2 plan approved")
        ]
        served = _serve_comments(monkeypatch, unmarked)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])

        _run_loop(runner, worktree, session_id="s-c-unmarked", snapshots=served.ctx)

        assert _CONSTRAINTS_HEADING not in _fix_prompts(runner)[0]

    def test_cycle_readding_ruled_out_token_parks(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-constraint-park")
        head_before = git_in(worktree, "rev-parse", "HEAD")
        served = _serve_comments(monkeypatch, [_foo_bar_comment()])
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _FOO_BAR_CONTENT)]
        )

        out, _ = _run_loop(
            runner, worktree, session_id="s-c-park", snapshots=served.ctx
        )

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert "new.py:1 adds foo_bar" in out.blocker.details
        assert git_in(worktree, "rev-parse", "HEAD") == head_before

    def test_operator_login_none_fails_closed_no_constraints(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-constraint-nologin")
        served = _serve_comments(monkeypatch, [_foo_bar_comment()], login=None)
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _FOO_BAR_CONTENT)]
        )

        out, _ = _run_loop(
            runner, worktree, session_id="s-c-nologin", snapshots=served.ctx
        )

        assert out.status == "stage_complete"
        assert _CONSTRAINTS_HEADING not in _fix_prompts(runner)[0]


def _marker_comment(token: str, created_at: str, comment_id: str) -> dict[str, object]:
    comment = _foo_bar_comment()
    comment["body"] = (
        f"## Pre-flight Resolutions (operator)\n\nDo not add `{token}`.\n"
        "<!-- auto-dev-preflight-resolutions -->"
    )
    comment["createdAt"] = created_at
    comment["id"] = comment_id
    return comment


class TestConstraintsOffGitHubThroughLoop:
    """#3712: off GitHub the evaluator binds by operator id, not by login."""

    def test_an_operator_id_comment_binds_without_a_resolved_login(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-mcp-constraint")
        served = _serve_comments(
            monkeypatch,
            [_foo_bar_comment()],
            login=None,
            github=False,
            operator_ids=(_LOGIN,),
        )
        runner = _FixLoopRunner(
            [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _FOO_BAR_CONTENT)]
        )

        out, _ = _run_loop(
            runner, worktree, session_id="s-mcp-constraint", snapshots=served.ctx
        )

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert _CONSTRAINTS_HEADING in _fix_prompts(runner)[0]
        assert _source_of(out) is OperatorConstraintsSource.COMMENT

    def test_a_comment_by_a_non_operator_id_binds_nothing(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-mcp-constraint-other")
        served = _serve_comments(
            monkeypatch,
            [_foo_bar_comment()],
            login=None,
            github=False,
            operator_ids=("someone-else",),
        )
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])

        out, _ = _run_loop(
            runner, worktree, session_id="s-mcp-other", snapshots=served.ctx
        )

        assert out.status == "stage_complete"
        assert _CONSTRAINTS_HEADING not in _fix_prompts(runner)[0]
        assert _source_of(out) is OperatorConstraintsSource.NONE

    def test_the_newest_comment_is_the_last_in_snapshot_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Never a string ``max`` over ``createdAt``: the later-in-order comment
        wins even though its timestamp sorts lower."""
        served = _serve_comments(
            monkeypatch,
            [
                _marker_comment("older_tok", "2026-10-09T00:00:00Z", "c1"),
                _marker_comment("newer_tok", "2026-10-01T00:00:00Z", "c2"),
            ],
            login=None,
            github=False,
            operator_ids=(_LOGIN,),
        )

        loaded = _load(served)

        assert loaded is not None
        assert loaded.forbidden_tokens == frozenset({"newer_tok"})

    def test_github_still_takes_the_max_created_at(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        served = _serve_comments(
            monkeypatch,
            [
                _marker_comment("older_tok", "2026-10-09T00:00:00Z", "c1"),
                _marker_comment("newer_tok", "2026-10-01T00:00:00Z", "c2"),
            ],
        )

        loaded = _load(served)

        assert loaded is not None
        assert loaded.forbidden_tokens == frozenset({"older_tok"})


def _load(served: ServedSnapshot) -> object:
    return _driver._load_constraints(served.snapshot, served.ctx, _task(), None)


def _driver_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _DRIVER_LOGGER]


class TestLoadConstraintsObservability:
    def test_comments_fetch_none_logs_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, None)

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _load(served)

        (record,) = _driver_records(caplog)
        assert loaded is None
        assert record.levelname == "WARNING"
        assert record.msg == (
            "codex fix loop: operator-constraint comments unavailable "
            "(ticket=%s); continuing without operator constraints"
        )
        assert record.args == ("T-1",)

    def test_operator_login_none_logs_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, _observed_comments(), login=None)

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _load(served)

        (record,) = _driver_records(caplog)
        assert loaded is None
        assert record.levelname == "WARNING"
        assert record.msg == (
            "codex fix loop: operator login unresolved (ticket=%s); marker "
            "comments are ignored (fail closed)"
        )
        assert record.args == ("T-1",)

    def test_marker_comment_with_zero_tokens_logs_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        comment = _foo_bar_comment()
        comment["body"] = "Proceed.\n<!-- auto-dev-preflight-resolutions -->"
        served = _serve_comments(monkeypatch, [comment])

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _load(served)

        (record,) = _driver_records(caplog)
        assert loaded is not None
        assert record.levelname == "WARNING"
        assert "yielded no forbidden tokens or kinds" in record.getMessage()
        assert record.args == (
            "IC_kwDOPLACEHOLDER000000077",
            "T-1",
            "2026-10-08T00:00:00Z",
        )

    def test_active_constraints_log_info(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, _observed_comments())

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _load(served)

        (record,) = _driver_records(caplog)
        assert loaded is not None
        assert record.levelname == "INFO"
        assert record.msg == (
            "codex fix loop: operator constraints active (ticket=%s, "
            "comment_created_at=%s, tokens=%d, kinds=%d)"
        )
        # #3204: the observed comment's `;` after "A7" now cuts the Deferred
        # sentence before `TicketTask`, so tokens drop {TicketTask, sessions_lock}
        # to {sessions_lock}. Kinds stay {LOCK}.
        assert record.args == ("T-1", "2026-10-07T22:06:12Z", 1, 1)

    def test_no_marker_comment_logs_nothing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        unmarked = [
            c
            for c in _observed_comments()
            if "auto-dev-preflight-resolutions" not in str(c["body"])
        ]
        served = _serve_comments(monkeypatch, unmarked)

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _load(served)

        assert loaded is None
        assert _driver_records(caplog) == []


# ---------------------------------------------------------------------------
# #2964: constraints recorded on the cw row with `cw review constrain`
# ---------------------------------------------------------------------------

_ROW_FOO_BAR = "Do not add `foo_bar`."
_LINEAR_CONFIG = "tracking:\n  primary:\n    system: linear\n"


def _row_task(*texts: str) -> TicketTask:
    return _make_ticket_task(
        ticket_id="T-1",
        client="test",
        stage=Stage.REVIEW,
        scope_hint="small",
        operator_constraints=[
            OperatorConstraint(
                text=text,
                recorded_at=datetime(2026, 11, 5, 10, 0, tzinfo=UTC),
                actor="octocat",
                round=n,
            )
            for n, text in enumerate(texts, start=1)
        ],
    )


def _no_comment_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        msg = "a non-GitHub tracker must not fetch comments"
        raise AssertionError(msg)

    monkeypatch.setattr("cw.ticket_snapshot._fetch.fetch_issue_snapshot", _boom)


def _foo_bar_runner() -> _FixLoopRunner:
    return _FixLoopRunner(
        [_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor("new.py", _FOO_BAR_CONTENT)]
    )


class TestRowConstraintsThroughLoop:
    def test_non_github_tracker_row_constraint_parks_with_no_fetch(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Spec case 1: the row reaches the fix loop on a linear tracker."""
        worktree = _worktree(make_git_repo, "wt-row-linear")
        commit_tracked_file(worktree, ".claude/project-config.yaml", _LINEAR_CONFIG)
        _no_comment_fetch(monkeypatch)
        head_before = git_in(worktree, "rev-parse", "HEAD")
        runner = _foo_bar_runner()

        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-row-linear",
            task=_row_task(_ROW_FOO_BAR),
            snapshots=login_context(github=False),
        )

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert "new.py:1 adds foo_bar" in out.blocker.details
        assert "recorded on the cw row with `cw review constrain`" in (
            out.blocker.details
        )
        assert git_in(worktree, "rev-parse", "HEAD") == head_before
        assert _CONSTRAINTS_HEADING in _fix_prompts(runner)[0]
        assert _ROW_FOO_BAR in _fix_prompts(runner)[0]

    def test_github_marker_mirror_is_dropped_but_row_still_parks(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Spec case 2: the agent-authored mirror never counts; the row does."""
        worktree = _worktree(make_git_repo, "wt-row-mirror")
        mirror = _foo_bar_comment()
        mirror["body"] = f"{mirror['body']}\n\n{AGENT_COMMENT_MARKER}"
        assert RESOLUTIONS_MARKER in str(mirror["body"])
        served = _serve_comments(monkeypatch, [mirror])
        head_before = git_in(worktree, "rev-parse", "HEAD")

        out, _ = _run_loop(
            _foo_bar_runner(),
            worktree,
            session_id="s-row-mirror",
            task=_row_task(_ROW_FOO_BAR),
            snapshots=served.ctx,
        )

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert "auto-dev-preflight-resolutions comment" not in out.blocker.details
        assert git_in(worktree, "rev-parse", "HEAD") == head_before

    def test_control_pair_unconstrained_commits_constrained_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """Spec case 3: the same fixture and runner, with and without a row."""
        free = _worktree(make_git_repo, "wt-row-control-free")
        bound = _worktree(make_git_repo, "wt-row-control-bound")
        bound_head = git_in(bound, "rev-parse", "HEAD")

        free_out, _ = _run_loop(
            _foo_bar_runner(),
            free,
            session_id="s-row-control-free",
            task=_row_task(),
        )
        bound_out, _ = _run_loop(
            _foo_bar_runner(),
            bound,
            session_id="s-row-control-bound",
            task=_row_task(_ROW_FOO_BAR),
        )

        assert free_out.status == "stage_complete"
        assert free_out.review.had_real_commit == "committed"
        assert "foo_bar" in git_in(free, "show", "HEAD:new.py")
        assert bound_out.blocker is not None
        assert bound_out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert git_in(bound, "rev-parse", "HEAD") == bound_head

    def test_unresolved_login_still_enforces_the_row(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-row-nologin")
        served = _serve_comments(monkeypatch, [_foo_bar_comment()], login=None)

        out, _ = _run_loop(
            _foo_bar_runner(),
            worktree,
            session_id="s-row-nologin",
            task=_row_task(_ROW_FOO_BAR),
            snapshots=served.ctx,
        )

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION

    def test_row_and_comment_constraints_are_additive(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        served = _serve_comments(monkeypatch, [_foo_bar_comment()])
        loaded = _driver._load_constraints(
            served.snapshot,
            served.ctx,
            _row_task("Do not add `baz_qux`."),
            None,
        )
        assert loaded is not None
        assert loaded.forbidden_tokens == frozenset({"foo_bar", "baz_qux"})
        assert loaded.comment_id == "IC_kwDOPLACEHOLDER000000077"
        assert [rule.from_row for rule in loaded.rules] == [False, True]

        baz = _worktree(make_git_repo, "wt-row-additive-baz")
        out, _ = _run_loop(
            _FixLoopRunner(
                [_MF_DOC, _CLEAN_DOC],
                fix_behaviors=[_editor("new.py", "baz_qux = 1\n")],
            ),
            baz,
            session_id="s-row-additive",
            task=_row_task("Do not add `baz_qux`."),
            snapshots=served.ctx,
        )
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_FIX_CONSTRAINT_VIOLATION
        assert "adds baz_qux" in out.blocker.details


class TestRowConstraintsObservability:
    def test_active_row_constraints_log_info(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, [])

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _driver._load_constraints(
                served.snapshot,
                served.ctx,
                _row_task(_ROW_FOO_BAR, "Never add a lock."),
                None,
            )

        (record,) = _driver_records(caplog)
        assert loaded is not None
        assert loaded.comment_id is None
        assert record.levelname == "INFO"
        assert record.msg == (
            "codex fix loop: row constraints active (ticket=%s, entries=%d, "
            "tokens=%d, kinds=%d)"
        )
        assert record.args == ("T-1", 2, 1, 1)

    def test_row_constraints_with_nothing_to_enforce_log_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, [])

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _driver._load_constraints(
                served.snapshot,
                served.ctx,
                _row_task("Prefer the existing helper."),
                None,
            )

        (record,) = _driver_records(caplog)
        assert loaded is not None
        assert record.levelname == "WARNING"
        assert record.msg == (
            "codex fix loop: row constraints for %s yielded no forbidden tokens "
            "or kinds (entries=%d); the constraint guard has nothing to enforce"
        )
        assert record.args == ("T-1", 1)

    def test_login_none_logs_the_comment_warning_then_the_row_line(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, [], login=None)

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _driver._load_constraints(
                served.snapshot, served.ctx, _row_task(_ROW_FOO_BAR), None
            )

        warning, info = _driver_records(caplog)
        assert loaded is not None
        assert "operator login unresolved" in warning.getMessage()
        assert info.levelname == "INFO"
        assert "row constraints active" in info.getMessage()


# ---------------------------------------------------------------------------
# #2984: plan-derived decisions in the fix loop
# ---------------------------------------------------------------------------

_DECIDED_BLOCK_LEAD = (
    "The approved plan recorded these choices on purpose. Do not build code "
    "that reverses or works around them, even when a finding asks you to; "
    "leave such a finding alone:"
)
_DECIDED_NON_GOAL = "Do not add `foo_bar`; the plan keeps the existing helper."
_CONTEST_QUOTE = "Non-goal: keep the legacy retry path. It deadlocks on a full queue."
_CONTEST_REASON = "review_operator_actionable"
_MF_A_MARKED = {**_MF_A, "contests_decision": _CONTEST_QUOTE}
_MF_B_MARKED = {**_MF_B, "contests_decision": _CONTEST_QUOTE}
_MF_A_GAP = {**_MF_A, "evidence_gap": _EVIDENCE_GAP}
_MF_B_GAP = {**_MF_B, "evidence_gap": _EVIDENCE_GAP}
_GAP_HEADLINE = "OPERATOR EVIDENCE REQUIRED"


def _decided_row_task(*entries: tuple[str, str]) -> TicketTask:
    """A review-stage row carrying ``(kind, text)`` entries, numbered in order."""
    return _make_ticket_task(
        ticket_id="T-1",
        client="test",
        stage=Stage.REVIEW,
        scope_hint="small",
        operator_constraints=[
            _make_constraint(text, kind=kind, round_=n)
            for n, (kind, text) in enumerate(entries, start=1)
        ],
    )


class TestDecidedScopeThroughLoop:
    def test_fix_prompt_includes_the_decided_block(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-2984-prompt")
        runner = _foo_bar_runner()

        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-2984-prompt",
            task=_decided_row_task(("non_goal", _DECIDED_NON_GOAL)),
        )

        # Prompt text only: the plan entry names `foo_bar` and the fix adds it,
        # yet the hard-park guard never fires for plan-derived entries.
        assert out.status == "stage_complete"
        prompt = _fix_prompts(runner)[0]
        assert _DECIDED_BLOCK_LEAD in prompt
        assert _DECIDED_NON_GOAL in prompt

    def test_load_constraints_on_a_plan_only_row_logs_no_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        served = _serve_comments(monkeypatch, [])

        with caplog.at_level(logging.INFO, logger=_DRIVER_LOGGER):
            loaded = _driver._load_constraints(
                served.snapshot,
                served.ctx,
                _decided_row_task(("non_goal", _DECIDED_NON_GOAL)),
                None,
            )

        assert loaded is not None
        assert _DECIDED_NON_GOAL in loaded.decided_body
        assert loaded.rules == ()
        messages = [r.getMessage() for r in _driver_records(caplog)]
        assert not any("nothing to enforce" in m for m in messages)
        assert not any(r.levelname == "WARNING" for r in _driver_records(caplog))


class TestContestedDecisionThroughLoop:
    def test_cycle_zero_contest_parks_without_a_fix_cycle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-2984-c0")
        head_before = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_doc([_MF_A_MARKED]), _CLEAN_DOC])

        out, verdict = _run_loop(runner, worktree, session_id="s-2984-c0")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert "OPERATOR DECISION REQUIRED" in out.blocker.details
        assert _CONTEST_QUOTE in out.blocker.details
        assert runner.fix_calls == 0
        assert verdict is not None
        assert git_in(worktree, "rev-parse", "HEAD") == head_before

    def test_cycle_zero_contest_beside_an_unmarked_must_fix_parks_both(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-2984-c0-mixed")
        runner = _FixLoopRunner(
            [_doc([_MF_A_MARKED, _MF_B]), _CLEAN_DOC], fix_behaviors=[_editor()]
        )

        out, verdict = _run_loop(runner, worktree, session_id="s-2984-c0-mixed")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert runner.fix_calls == 0
        # The operator sees both findings at once.
        assert "MFA" in out.blocker.details
        assert "MFB" in out.blocker.details
        assert _CONTEST_QUOTE in out.blocker.details
        assert verdict is not None
        assert has_held_findings(verdict)

    def test_contest_first_seen_in_a_cycle_one_rereview_parks(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-2984-c1")
        # Cycle 0: one plain MUST_FIX (A). The fix runs; the re-review still
        # holds A and now also a marked B that was never raised before.
        runner = _FixLoopRunner(
            [_MF_DOC, _doc([_MF_A, _MF_B_MARKED]), _CLEAN_DOC],
            fix_behaviors=[_editor(), _editor("fix2.py")],
        )

        out, verdict = _run_loop(runner, worktree, session_id="s-2984-c1")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert runner.fix_calls == 1
        details = out.blocker.details
        assert "OPERATOR DECISION REQUIRED" in details
        assert _CONTEST_QUOTE in details
        assert "MFB" in details
        # The earlier, still-open finding is reported in the same comment as
        # unresolved rather than dropped or silently re-fixed.
        assert "MFA" in details
        assert verdict is not None
        by_summary = {af.finding.summary: af for af in verdict.accepted}
        assert by_summary["MFA"].disposition == "unresolved"
        assert has_held_findings(verdict)

    def test_stamped_contest_never_enters_the_open_findings_tracker(self) -> None:
        stamped = _accepted(_MF_A_MARKED).model_copy(
            update={"disposition": "operator_actionable"}
        )
        still_open = _accepted(_MF_B)

        updated = _track_cycle0({}, [stamped, still_open])

        assert list(updated) == [_open_finding_key(still_open.finding)]


def _dispositions(verdict: ReviewVerdict | None) -> dict[str, str]:
    assert verdict is not None
    return {af.finding.summary: af.disposition for af in verdict.accepted}


class TestEvidenceGapThroughLoop:
    """#3793: a gap parks only the unverifiable finding, never a regress."""

    def test_pure_gap_cycle_zero_parks_without_a_fix_cycle(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-3793-pure")
        head_before = git_in(worktree, "rev-parse", "HEAD")
        runner = _FixLoopRunner([_doc([_MF_A_GAP]), _CLEAN_DOC])

        out, verdict = _run_loop(runner, worktree, session_id="s-3793-pure")

        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert out.blocker.reason != CODEX_MUST_FIX_FINDINGS
        assert runner.fix_calls == 0
        assert f"**{_GAP_HEADLINE}" in out.blocker.details
        assert "MFA" in out.blocker.details
        assert _EVIDENCE_GAP in out.blocker.details
        assert _dispositions(verdict) == {"MFA": "operator_actionable"}
        assert git_in(worktree, "rev-parse", "HEAD") == head_before

    def test_gap_beside_an_unmarked_must_fix_repairs_then_parks_the_gap(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-3793-mixed")
        head_before = git_in(worktree, "rev-parse", "HEAD")
        # The re-review is clean: it does not re-raise the gap, so only the
        # cycle-0 carry can put it back in front of the operator.
        runner = _FixLoopRunner(
            [_doc([_MF_A_GAP, _MF_B]), _CLEAN_DOC], fix_behaviors=[_editor()]
        )

        out, verdict = _run_loop(runner, worktree, session_id="s-3793-mixed")

        assert runner.fix_calls == 1
        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert _GAP_HEADLINE in out.blocker.details
        assert "MFA" in out.blocker.details
        assert _dispositions(verdict)["MFA"] == "operator_actionable"
        assert out.review.fix_cycles_used == 1
        assert git_in(worktree, "rev-parse", "HEAD") != head_before

    def test_gap_first_raised_in_a_cycle_one_rereview_parks_at_convergence(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-3793-c1")
        # Cycle 0: one plain MUST_FIX (A). The re-review still holds A and adds a
        # gap B; unlike a contest it does not park, so a second fix runs and the
        # clean third review (which no longer raises B) converges.
        runner = _FixLoopRunner(
            [_MF_DOC, _doc([_MF_A, _MF_B_GAP]), _CLEAN_DOC],
            fix_behaviors=[_editor(), _editor("fix2.py")],
        )

        out, verdict = _run_loop(runner, worktree, session_id="s-3793-c1")

        assert runner.fix_calls == 2
        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert _GAP_HEADLINE in out.blocker.details
        assert "MFB" in out.blocker.details
        assert _dispositions(verdict)["MFB"] == "operator_actionable"

    def test_exhausted_loop_still_lists_the_carried_gap(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-3793-cap")
        runner = _FixLoopRunner([_doc([_MF_A, _MF_B_GAP])])

        out, verdict = _run_loop(runner, worktree, session_id="s-3793-cap")

        assert runner.fix_calls == _MAX_FIX_CYCLES
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert "BLOCKING" in out.blocker.details
        assert _GAP_HEADLINE in out.blocker.details
        assert "MFB" in out.blocker.details
        assert _dispositions(verdict)["MFB"] == "operator_actionable"

    def test_contest_beside_a_gap_parks_the_whole_verdict(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-3793-contest")
        runner = _FixLoopRunner(
            [_doc([_MF_A_MARKED, _MF_B_GAP]), _CLEAN_DOC], fix_behaviors=[_editor()]
        )

        out, verdict = _run_loop(runner, worktree, session_id="s-3793-contest")

        assert runner.fix_calls == 0
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert "OPERATOR DECISION REQUIRED" in out.blocker.details
        assert _GAP_HEADLINE in out.blocker.details
        assert "MFA" in out.blocker.details
        assert "MFB" in out.blocker.details
        assert verdict is not None
        assert has_held_findings(verdict, "decision_contest")
        assert has_held_findings(verdict, "evidence_gap")


def test_driver_threads_stall_and_budget_to_state(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree(make_git_repo, "wt-thread-knobs")
    start = git_in(worktree, "rev-parse", "HEAD")
    seen: dict[str, object] = {}
    real_cycle = _driver._run_fix_and_commit
    real_state = _driver.initial_divergence_state

    def _spy_cycle(**kwargs: object) -> object:
        seen.update(kwargs)
        return real_cycle(**kwargs)

    def _spy_state(**kwargs: object) -> object:
        seen["stall_cycles"] = kwargs["stall_cycles"]
        return real_state(**kwargs)

    monkeypatch.setattr(_driver, "_run_fix_and_commit", _spy_cycle)
    monkeypatch.setattr(_driver, "initial_divergence_state", _spy_state)

    _run_loop(
        _FixLoopRunner([_MF_DOC, _CLEAN_DOC]),
        worktree,
        stall_cycles=3,
        growth_budget_lines=7,
        growth_guard_enabled=False,
        cumulative_growth_budget_lines=9,
    )

    assert seen["stall_cycles"] == 3
    assert seen["growth_budget_lines"] == 7
    assert seen["growth_guard_enabled"] is False
    assert seen["constraints"] is None
    # #2648: one original finding, so the loop allowance is the per-finding 9.
    assert seen["loop_growth_budget"] == LoopGrowthBudget(
        start_sha=start, per_finding_lines=9, allowed_lines=9
    )


def test_driver_threads_tolerated_to_the_cycle(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3693: the driver hands the operator's tolerated paths to every cycle."""
    worktree = _worktree(make_git_repo, "wt-thread-tolerated")
    seen: dict[str, object] = {}
    real_cycle = _driver._run_fix_and_commit

    def _spy_cycle(**kwargs: object) -> object:
        seen.update(kwargs)
        return real_cycle(**kwargs)

    monkeypatch.setattr(_driver, "_run_fix_and_commit", _spy_cycle)

    _run_loop(
        _FixLoopRunner([_MF_DOC, _CLEAN_DOC]),
        worktree,
        tolerated=frozenset({"tol.py"}),
    )

    assert seen["tolerated"] == frozenset({"tol.py"})


def test_driver_threads_tolerated_to_every_role_guard(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4249: cycle 0 and every re-review guard their roles with the paths."""
    worktree = _worktree(make_git_repo, "wt-thread-tolerated-guard")
    tolerated: list[frozenset[str]] = []
    real_role = codex_roles._run_codex_role

    def _spy_role(**kwargs: Any) -> Any:
        tolerated.append(kwargs["owner"].tolerated)
        return real_role(**kwargs)

    monkeypatch.setattr(codex_roles, "_run_codex_role", _spy_role)

    _run_loop(
        _FixLoopRunner([_MF_DOC, _CLEAN_DOC]),
        worktree,
        tolerated=frozenset({"tol.py"}),
    )

    assert len(tolerated) >= 2
    assert set(tolerated) == {frozenset({"tol.py"})}


def test_driver_defaults_tolerated_to_the_empty_set(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = _worktree(make_git_repo, "wt-thread-tolerated-none")
    seen: dict[str, object] = {}
    real_cycle = _driver._run_fix_and_commit

    def _spy_cycle(**kwargs: object) -> object:
        seen.update(kwargs)
        return real_cycle(**kwargs)

    monkeypatch.setattr(_driver, "_run_fix_and_commit", _spy_cycle)

    _run_loop(_FixLoopRunner([_MF_DOC, _CLEAN_DOC]), worktree)

    assert seen["tolerated"] == frozenset()


# ---------------------------------------------------------------------------
# #2807: Claude confirm findings seeded into cycle 0
# ---------------------------------------------------------------------------


class TestSeedFindings:
    def _spy_rereview(self, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        """Record each re-review's ``prior_open_findings`` summaries."""
        seen: list[list[str]] = []
        real = _driver._rereview

        def _spy(**kwargs: object) -> object:
            prior = kwargs["prior_open_findings"]
            assert isinstance(prior, list)
            seen.append([finding.summary for finding in prior])
            return real(**kwargs)

        monkeypatch.setattr(_driver, "_rereview", _spy)
        return seen

    def test_a_seed_reaches_the_fix_prompt_and_the_rereview(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-seed-prompt")
        seen = self._spy_rereview(monkeypatch)
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

        out, _ = _run_loop(
            runner,
            worktree,
            session_id="s-seed-prompt",
            seed_findings=[_accepted(_MF_B)],
        )

        prompt = next(
            call["stdin"]
            for call in runner.calls
            if "workspace-write" in str(call["argv"])
        )
        assert isinstance(prompt, str)
        assert "MFA" in prompt
        assert "MFB" in prompt
        assert seen == [["MFA", "MFB"]]
        assert out.status == "stage_complete"
        assert out.review.must_fix_initial == 2

    def test_a_clean_cycle0_with_a_seed_still_enters_the_loop(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-seed-clean")
        seen = self._spy_rereview(monkeypatch)
        runner = _FixLoopRunner([_CLEAN_DOC], fix_behaviors=[_editor()])

        out, verdict = _run_loop(
            runner,
            worktree,
            session_id="s-seed-clean",
            seed_findings=[_accepted(_MF_B)],
        )

        assert runner.fix_calls == 1
        assert seen == [["MFB"]]
        assert out.status == "stage_complete"
        assert verdict is not None
        assert verdict.blocking is False

    def test_a_gap_only_cycle0_with_a_seed_still_runs_the_fix_loop(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-seed-gap")
        seen = self._spy_rereview(monkeypatch)
        runner = _FixLoopRunner(
            [_doc([_MF_A_GAP]), _CLEAN_DOC], fix_behaviors=[_editor()]
        )

        out, verdict = _run_loop(
            runner,
            worktree,
            session_id="s-seed-gap",
            seed_findings=[_accepted(_MF_B)],
        )

        assert runner.fix_calls >= 1
        # The re-review is told about the seed only, never the held gap.
        assert seen == [["MFB"]]
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert _GAP_HEADLINE in out.blocker.details
        assert "MFA" in out.blocker.details
        assert _dispositions(verdict)["MFA"] == "operator_actionable"

    def test_a_contest_cycle0_with_a_seed_merges_no_seed(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-seed-contest")
        runner = _FixLoopRunner(
            [_doc([_MF_A_MARKED]), _CLEAN_DOC], fix_behaviors=[_editor()]
        )

        out, verdict = _run_loop(
            runner,
            worktree,
            session_id="s-seed-contest",
            seed_findings=[_accepted(_MF_B)],
        )

        assert runner.fix_calls == 0
        assert out.blocker is not None
        assert out.blocker.reason == _CONTEST_REASON
        assert "MFB" not in out.blocker.details
        assert verdict is not None
        assert "MFB" not in _dispositions(verdict)

    def test_a_disabled_loop_ignores_seeds(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-seed-off")
        runner = _FixLoopRunner([_CLEAN_DOC])

        out, verdict = _run_loop(
            runner,
            worktree,
            session_id="s-seed-off",
            fix_loop_enabled=False,
            seed_findings=[_accepted(_MF_B)],
        )

        assert runner.fix_calls == 0
        assert out.status == "stage_complete"
        assert verdict is not None
        assert verdict.must_fix == []

    def test_a_seed_is_not_used_when_cycle0_parked_on_another_reason(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """An unrelated cycle-0 park (a mechanically rejected MUST_FIX) stands."""
        worktree = _worktree(make_git_repo, "wt-seed-mech")
        runner = _FixLoopRunner([_MF_MECH_REJECTED_DOC])

        out, _ = _run_loop(
            runner, worktree, session_id="s-seed-mech", seed_findings=[_accepted(_MF_B)]
        )

        assert runner.fix_calls == 0
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_MECHANICALLY_REJECTED

    def test_a_seed_is_ignored_when_cycle0_returned_no_verdict(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """No parseable document means no verdict to merge a seed into."""
        worktree = _worktree(make_git_repo, "wt-seed-unparse")
        runner = _FixLoopRunner(["not json{{"])

        out, verdict = _run_loop(
            runner,
            worktree,
            session_id="s-seed-unparse",
            seed_findings=[_accepted(_MF_B)],
        )

        assert runner.fix_calls == 0
        assert out.status == "blocked"
        assert out.blocker is not None
        assert out.blocker.reason == CODEX_REVIEW_UNPARSEABLE
        assert verdict is None

    def test_no_seeds_leave_the_loop_unchanged(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-seed-none")
        runner = _FixLoopRunner([_CLEAN_DOC])

        out, _ = _run_loop(runner, worktree, session_id="s-seed-none", seed_findings=())

        assert runner.fix_calls == 0
        assert out.status == "stage_complete"


# ---------------------------------------------------------------------------
# #2816: blocking mode unchanged; the cumulative budget spans a clean-mode run
# ---------------------------------------------------------------------------


def test_no_observer_forwards_no_settled_suppression(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocking mode: cycle 0 and every re-review get ``settled_suppression=None``."""
    worktree = _worktree(make_git_repo, "wt-no-suppression")
    seen: list[tuple[str, object]] = []
    real_review = review_pass.run_review
    real_rereview = _driver._rereview

    def _spy_review(**kwargs: object) -> object:
        seen.append(("review", kwargs["settled_suppression"]))
        return real_review(**kwargs)

    def _spy_rereview(**kwargs: object) -> object:
        seen.append(("rereview", kwargs["settled_suppression"]))
        return real_rereview(**kwargs)

    monkeypatch.setattr(review_pass, "run_review", _spy_review)
    monkeypatch.setattr(_driver, "_rereview", _spy_rereview)
    runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC], fix_behaviors=[_editor()])

    out, verdict = _run_loop(runner, worktree, session_id="s-no-suppression")

    assert seen == [("review", None), ("rereview", None)]
    assert out.status == "stage_complete"
    assert verdict is not None
    assert verdict.blocking is False


class _SuppressingObserver:
    """A ``CycleObserver`` whose ``suppress`` settles every re-review finding.

    Cycle 0 (the first ``suppress`` call) is returned unchanged so the loop
    enters; any later call stamps the whole verdict settled (nothing blocking).
    """

    def __init__(self) -> None:
        self.suppressed: list[str] = []

    def record(self, cycle_round: object) -> None:
        return None

    def suppress(self, verdict: ReviewVerdict) -> ReviewVerdict:
        self.suppressed.append(verdict.reviewed_sha)
        if len(self.suppressed) == 1:
            return verdict
        return verdict.model_copy(
            update={"accepted": [], "must_fix": [], "blocking": False}
        )


def test_rereview_forwards_and_applies_the_settled_suppression(
    make_git_repo: Callable[..., Path],
) -> None:
    """#2816: the REAL ``_rereview`` hands the observer's ``suppress`` to synthesis.

    Mirrors ``test_run_review_forwards_and_applies_the_settled_suppression``
    for cycles 1+: dropping the forwarding makes re-reviews ignore settled
    findings, so this stays blocking instead of coming back suppressed.
    """
    worktree = _worktree(make_git_repo, "wt-rereview-suppression")
    cycle0_sha = git_in(worktree, "rev-parse", "HEAD")
    observer = _SuppressingObserver()
    runner = _FixLoopRunner([_MF_DOC, _MF_DOC], fix_behaviors=[_editor()])

    out, verdict = _run_loop(
        runner, worktree, session_id="s-rereview-suppression", cycle_observer=observer
    )

    rereview_sha = git_in(worktree, "rev-parse", "HEAD")
    assert rereview_sha != cycle0_sha
    assert observer.suppressed == [cycle0_sha, rereview_sha]
    assert out.status == "stage_complete"
    assert verdict is not None
    assert verdict.blocking is False
    assert runner.fix_calls == 1


_ITERATION_LINES = 30


def _iterate(
    worktree: Path,
    iteration: int,
    *,
    lines: int = _ITERATION_LINES,
    run_growth: RunGrowth | None,
    seed_findings: list[AcceptedFinding] | None = None,
) -> AutoDevResult:
    """One clean-mode loop run whose single fix cycle nets +*lines* on new.py."""
    runner = _FixLoopRunner(
        [_MF_DOC, _CLEAN_DOC],
        fix_behaviors=[_cumulative_editors(iteration, lines=lines)[iteration - 1]],
    )
    extra: dict[str, object] = {"seed_findings": seed_findings or ()}
    if run_growth is not None:
        extra["run_growth"] = run_growth
    out, _ = _run_loop(
        runner,
        worktree,
        session_id=f"s-run-growth-{iteration}",
        cumulative_growth_budget_lines=40,
        **extra,
    )
    return out


class TestRunWideGrowthBudget:
    def test_second_iteration_parks_on_the_run_wide_total(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-run-growth"))
        start = git_in(worktree, "rev-parse", "HEAD")
        run = RunGrowth()

        first = _iterate(worktree, 1, run_growth=run)
        second = _iterate(worktree, 2, run_growth=run)

        assert first.status == "stage_complete"
        assert second.blocker is not None
        assert second.blocker.reason == CODEX_FIX_GROWTH_BUDGET
        assert "cumulative net non-test source lines +60" in second.blocker.details
        assert f"(pre-loop head {start[:12]})" in second.blocker.details
        assert run.start_sha == start

    def test_without_run_growth_each_loop_resets_its_anchor(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """Blocking-mode control: the per-loop anchor is preserved (#2648)."""
        worktree = _with_plan(_worktree(make_git_repo, "wt-run-growth-none"))

        first = _iterate(worktree, 1, run_growth=None)
        second = _iterate(worktree, 2, run_growth=None)

        assert first.status == "stage_complete"
        assert second.status == "stage_complete"

    def test_a_seeded_iteration_raises_the_allowance(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-run-growth-seed"))
        run = RunGrowth()

        first = _iterate(worktree, 1, run_growth=run)
        second = _iterate(worktree, 2, run_growth=run, seed_findings=[_accepted(_MF_B)])

        assert first.status == "stage_complete"
        assert second.status == "stage_complete"
        assert len(run.original_keys) == 2

    def test_a_long_chain_parks_where_the_run_total_passes_the_budget(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _with_plan(_worktree(make_git_repo, "wt-run-growth-chain"))
        run = RunGrowth()
        outcomes: list[AutoDevResult] = []
        for iteration in range(1, 9):
            outcomes.append(_iterate(worktree, iteration, lines=6, run_growth=run))
            if outcomes[-1].blocker is not None:
                break

        # +6 per iteration against 40: iterations 1-6 total 36, the 7th 42.
        assert len(outcomes) == 7
        assert [o.status for o in outcomes[:6]] == ["stage_complete"] * 6
        parked = outcomes[6]
        assert parked.blocker is not None
        assert parked.blocker.reason == CODEX_FIX_GROWTH_BUDGET
        assert "cumulative net non-test source lines +42" in parked.blocker.details


class TestEngineThreadedThroughTheLoop:
    """#3216: the driver's ``engine`` reaches cycle 0 and every re-review."""

    _SPEC = EngineRoundSpec(
        context=EngineContext(
            skill="repo-review",
            guarded_paths=(),
            ticket_id="T-1",
            client="test",
            default_branch="main",
        )
    )

    def _loop_with_spies(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        **loop_kwargs: object,
    ) -> dict[str, object]:
        worktree = _worktree(make_git_repo, name)
        result0, verdict = _blocking_stub(worktree)
        seen: dict[str, object] = {}

        def _cycle_zero(**kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
            seen["cycle_zero"] = kwargs["engine"]
            return result0, verdict

        clean_result, clean_verdict = _stage_complete(worktree)

        def _rereview(**kwargs: object) -> tuple[object, object, object]:
            seen["rereview"] = kwargs["engine"]
            return clean_result, clean_verdict, _stub_prepared()

        monkeypatch.setattr("cw.codex_fix_loop._driver._review_cycle_zero", _cycle_zero)
        monkeypatch.setattr("cw.codex_fix_loop._driver._rereview", _rereview)
        runner = _SequencedRunner([CodexRunResult(returncode=0, stdout="", stderr="")])
        _run_loop(runner, worktree, session_id=f"s-{name}", **loop_kwargs)
        return seen

    def test_the_engine_reaches_cycle_zero_and_the_rereview(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._loop_with_spies(
            make_git_repo, monkeypatch, "wt-engine-thread", engine=self._SPEC
        )

        assert seen == {"cycle_zero": self._SPEC, "rereview": self._SPEC}

    def test_without_an_engine_both_passes_get_none(
        self, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._loop_with_spies(make_git_repo, monkeypatch, "wt-engine-none")

        assert seen == {"cycle_zero": None, "rereview": None}


class TestDriverSurfaceAfterReviewPassSplit:
    """The #2888 split moved the review pass without changing the driver's surface."""

    @pytest.mark.parametrize(
        "name",
        [
            "run_review_with_fix_loop",
            "_rereview",
            "_review_cycle_zero",
            "_cycle_exit",
            "_ledger_park",
            "_budget_park",
            "_loop_inputs",
            "_load_constraints",
            "_should_seed",
            "_stamp_debt",
            "_remaining_budget",
            "_fix_timeout",
            "_run_fix_and_commit",
            "is_diverging",
            "_refuse_unread_coverage",
            "time",
        ],
    )
    def test_driver_keeps_the_name_tests_patch_by(self, name: str) -> None:
        assert hasattr(_driver, name)

    def test_package_reexports_are_unchanged(self) -> None:
        import cw.codex_fix_loop as package

        assert set(package.__all__) == {
            "FIX_CYCLE_FLOOR_SECONDS",
            "_MAX_FIX_CYCLES",
            "CycleObserver",
            "CycleRound",
            "RoundStop",
            "RunGrowth",
            "_build_fix_codex_argv",
            "_build_fix_prompt",
            "_commit_fix_cycle",
            "run_review_with_fix_loop",
        }
        assert package.run_review_with_fix_loop is _driver.run_review_with_fix_loop
        assert package.FIX_CYCLE_FLOOR_SECONDS is _driver.FIX_CYCLE_FLOOR_SECONDS
        assert package._MAX_FIX_CYCLES is _driver._MAX_FIX_CYCLES

    def test_review_pass_functions_live_in_review_pass(self) -> None:
        assert _driver._rereview is review_pass._rereview
        assert _driver._review_cycle_zero is review_pass._review_cycle_zero
        assert review_pass._rereview.__module__ == "cw.codex_fix_loop.review_pass"


# ---------------------------------------------------------------------------
# #3055 (RFC 0018 S3): Review.operator_constraints_source on terminal reviews
# ---------------------------------------------------------------------------

_NEUTRAL_ROW = "Keep the public API stable."


def _source_of(out: AutoDevResult) -> OperatorConstraintsSource | None:
    return out.review.operator_constraints_source


class TestOperatorConstraintsSourceStamp:
    @pytest.mark.parametrize(
        ("github", "comments", "rows", "expected"),
        [
            (True, [], (), OperatorConstraintsSource.NONE),
            (True, "observed", (), OperatorConstraintsSource.COMMENT),
            (
                True,
                "observed",
                (_NEUTRAL_ROW,),
                OperatorConstraintsSource.COMMENT_AND_ROW,
            ),
            (False, None, (_NEUTRAL_ROW,), OperatorConstraintsSource.ROW),
            (False, None, (), OperatorConstraintsSource.TRACKER_UNREADABLE),
            # No readable snapshot on GitHub: the absence proves nothing.
            (True, None, (), OperatorConstraintsSource.TRACKER_UNREADABLE),
            # A snapshot off GitHub with no operator_ids binds nothing.
            (False, [], (), OperatorConstraintsSource.TRACKER_UNREADABLE),
        ],
    )
    def test_clean_exit_carries_the_source(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
        github: bool,
        comments: str | list[dict[str, object]] | None,
        rows: tuple[str, ...],
        expected: OperatorConstraintsSource,
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-src-clean")
        served = _serve_comments(
            monkeypatch,
            _observed_comments() if comments == "observed" else comments,
            github=github,
        )
        runner = _FixLoopRunner([_MF_DOC, _CLEAN_DOC])

        out, verdict = _run_loop(
            runner,
            worktree,
            session_id="s-src-clean",
            task=_row_task(*rows) if rows else None,
            snapshots=served.ctx,
        )

        assert out.status == "stage_complete"
        assert _source_of(out) is expected
        assert verdict is not None
        assert verdict.review.operator_constraints_source is expected

    def test_cap_park_carries_the_source(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-src-cap")
        out, _ = _run_loop(_FixLoopRunner([_MF_DOC]), worktree, session_id="s-src-cap")

        assert out.blocker is not None
        assert out.blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert _source_of(out) is OperatorConstraintsSource.TRACKER_UNREADABLE

    def test_fix_failure_park_carries_no_source(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        """A3: _park_fix_failure never builds a finalized review."""
        worktree = _worktree(make_git_repo, "wt-src-fixfail")
        runner = _FixLoopRunner(
            [_MF_DOC],
            fix_behaviors=[CodexRunResult(returncode=1, stdout="", stderr="boom")],
        )

        out, _ = _run_loop(runner, worktree, session_id="s-src-fixfail")

        assert out.blocker is not None
        assert out.blocker.reason == "codex_error"
        assert _source_of(out) is None

    def test_absent_when_the_fix_loop_is_off(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-src-off")
        out, _ = _run_loop(
            _FixLoopRunner([_MF_DOC]),
            worktree,
            session_id="s-src-off",
            fix_loop_enabled=False,
        )

        assert _source_of(out) is None
        assert (
            "operator_constraints_source" not in out.model_dump(mode="json")["review"]
        )

    def test_absent_when_cycle_zero_is_clean(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        worktree = _worktree(make_git_repo, "wt-src-c0clean")
        out, _ = _run_loop(
            _FixLoopRunner([_CLEAN_DOC]), worktree, session_id="s-src-c0clean"
        )

        assert out.status == "stage_complete"
        assert _source_of(out) is None


@pytest.mark.parametrize("source", [*OperatorConstraintsSource, None])
def test_finalize_review_copies_the_cycle0_source(
    source: OperatorConstraintsSource | None,
) -> None:
    """Every exit through _finalize_review (budget, ledger, divergence,
    contested, fence-breach, cap and clean) carries cycle 0's stamp."""
    from cw.codex_fix_loop.park import _finalize_review

    verdict = consolidate_verdict(
        [_make_reviewer_doc(_make_finding(severity="MUST_FIX"))],
        _make_diff(),
        reviewed_sha="abc",
    )
    cycle0 = verdict.review.model_copy(update={"operator_constraints_source": source})

    review = _finalize_review(
        cycle0_review=cycle0,
        final_verdict=verdict,
        open_findings={},
        cycle_count=1,
        had_real_commit=False,
    )

    assert review.operator_constraints_source is source
