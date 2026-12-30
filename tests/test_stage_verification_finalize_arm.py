"""Tests for cw.stage_verification.finalize_arm: the seam check, the arm, verification
    (#3062).

``prep_pr_finalize.py`` is a stub under the per-test HOME (the arm goes through
that script only; cw never calls ``gh pr merge``). ``gh`` reads for the
verification come from a scripted :class:`FakeGhCli`.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest

from cw.reconcile.review_recipes.repair_git import ArmOutcome, _tail
from cw.stage_verification.finalize_arm import (
    _VERIFIED_STATES,
    DRAFT_FLIPPED_FRICTION,
    FAILING_CHECKS_PREFIX,
    FREEZE_PREFIX,
    PR_CONFLICTING_PREFIX,
    ArmResult,
    _refusal,
    arm,
    check_automerge_allowed,
    mark_adopted_ready,
    verify_pr_state,
)
from cw.stage_verification.finalize_pr import PR_MERGED, PR_OPEN
from cw.stage_verification.finalize_result import FinalizeBlock
from cw.stage_verification.posted_text import WITHHELD
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.git_repos import add_bare_origin, git_in
from tests._shared.secret_cut_cases import (
    CUT_LEAK_MARKER,
    CUT_SECRET_CASES,
    NEXT_LINE_SECRET_CASES,
    NEXT_LINE_VALUE,
)
from tests._tool_fakes import (
    ARM_VIEW_ARMED,
    FakeGhCli,
    ScriptStub,
    gh_calls,
    stub_gh_arm,
    stub_prep_pr_finalize,
)

_REAL_SCRIPT = (
    Path(__file__).resolve().parents[1] / ".claude" / "scripts" / "prep_pr_finalize.py"
)
_URL = "https://github.com/o/r/pull/7"
_HEAD = "a" * 40
_PR_INFO: dict[str, object] = {"number": 7, "url": _URL}
_HEAD_FIELDS = "headRefName,headRefOid,baseRefName,state,autoMergeRequest"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "wt"
    path.mkdir()
    return path


def _stub(**kwargs: Any) -> ScriptStub:
    """The shared ``prep_pr_finalize.py`` stub, installed under the per-test HOME."""
    return stub_prep_pr_finalize(Path.home(), **kwargs)


def _blocked(value: bool | FinalizeBlock) -> FinalizeBlock:
    assert isinstance(value, FinalizeBlock)
    return value


# --- check-automerge-allowed --------------------------------------------------


class TestCheckAutomergeAllowed:
    def test_exit_zero_permits(self, repo: Path) -> None:
        stub = _stub(check_exit=0)
        assert check_automerge_allowed(repo, _PR_INFO) is True
        assert stub.calls() == [["check-automerge-allowed", "--repo-path", str(repo)]]

    def test_exit_one_means_auto_merge_false_with_no_block(self, repo: Path) -> None:
        _stub(check_exit=1)
        assert check_automerge_allowed(repo, _PR_INFO) is False

    @pytest.mark.parametrize("code", [2, 3, 99])
    def test_other_codes_are_an_invocation_error_block(
        self, repo: Path, code: int
    ) -> None:
        _stub(check_exit=code, check_stderr="usage: nope")
        block = _blocked(check_automerge_allowed(repo, _PR_INFO))
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is False
        assert f"arm-automerge invocation error (exit {code}, not a gh failure)" in (
            block.details
        )
        assert "usage: nope" in block.details
        assert block.pr_info == _PR_INFO

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_a_secret_straddling_the_cut_never_reaches_the_details(
        self, repo: Path, secret: str, marker: str
    ) -> None:
        _stub(check_exit=2, check_stderr=secret)
        block = _blocked(check_automerge_allowed(repo, _PR_INFO))
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details

    def test_a_missing_script_is_an_invocation_error_block(self, repo: Path) -> None:
        block = _blocked(check_automerge_allowed(repo, _PR_INFO))
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is False
        assert "prep_pr_finalize.py" in block.details
        assert block.pr_info == _PR_INFO

    def test_the_repo_local_script_wins_over_home(self, repo: Path) -> None:
        _stub(check_exit=1)
        local = repo / ".claude" / "scripts" / "prep_pr_finalize.py"
        local.parent.mkdir(parents=True)
        local.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        assert check_automerge_allowed(repo, _PR_INFO) is True

    @pytest.mark.parametrize(
        "error", [OSError("boom"), subprocess.TimeoutExpired("check", 1)]
    )
    def test_a_check_that_cannot_finish_is_retryable_unavailable(
        self, repo: Path, error: BaseException
    ) -> None:
        _stub()
        with patch(
            "cw.stage_verification.finalize_arm.subprocess.run", side_effect=error
        ):
            block = _blocked(check_automerge_allowed(repo, _PR_INFO))
        assert block.reason == "operator_unavailable"
        assert block.retry_eligible is True


class TestRealScriptBaseRefVeto:
    """The committed copy on the PR's base reaches codex finalize (ADR-0026)."""

    def test_base_ref_false_with_branch_true_is_disallowed(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        main = make_git_repo("main-checkout")
        _write_project_config_yaml(main, "pr:\n  auto_merge: false\n")
        git_in(main, "add", ".claude")
        git_in(main, "commit", "-m", "human merge")
        add_bare_origin(main)
        git_in(main, "checkout", "-b", "feature")
        _write_project_config_yaml(main, "pr:\n  auto_merge: true\n")
        script = main / ".claude" / "scripts" / "prep_pr_finalize.py"
        script.parent.mkdir(parents=True)
        script.symlink_to(_REAL_SCRIPT)
        fake_bin = stub_gh_arm(tmp_path, [(0, "", ARM_VIEW_ARMED)])
        monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")

        assert check_automerge_allowed(main, _PR_INFO) is False
        assert [c[:2] for c in gh_calls(fake_bin)] == [["pr", "view"]]


# --- arm-automerge ------------------------------------------------------------


def _arm(repo: Path) -> ArmResult:
    return arm(repo, pr_number=7, head_sha=_HEAD, pr_info=_PR_INFO)


class TestArm:
    def test_exit_zero_is_armed_and_pins_the_head(self, repo: Path) -> None:
        stub = _stub(arm_exit=0, arm_stdout=json.dumps({"status": "armed"}))
        assert _arm(repo) == ArmResult(armed=True)
        assert stub.calls() == [
            ["arm-automerge", "7", "--repo-path", str(repo), "--head-sha", _HEAD]
        ]

    def test_exit_one_is_a_retryable_refusal_with_verbatim_gh_stderr(
        self, repo: Path
    ) -> None:
        refusal = (
            "refusing to allow an OAuth App to create or update workflow "
            "`.github/workflows/ci.yml` without `workflow` scope"
        )
        _stub(
            arm_exit=1,
            arm_stdout=json.dumps({"status": "failed", "gh_stderr": refusal}),
        )
        result = _arm(repo)
        assert result.armed is False
        block = result.block
        assert block is not None
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is True
        assert refusal in block.details
        assert ".github/workflows" in block.details
        assert "changelog-sync" not in block.details
        assert block.pr_info == _PR_INFO

    def test_a_changelog_freeze_refusal_names_changelog_sync(self, repo: Path) -> None:
        stderr = f"{FREEZE_PREFIX} CHANGELOG.md drifted from main"
        _stub(arm_exit=1, arm_stdout=json.dumps({"gh_stderr": stderr}))
        block = _arm(repo).block
        assert block is not None
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is True
        assert stderr in block.details
        assert "cw worktree changelog-sync" in block.details

    def test_a_freeze_prefix_inside_the_stderr_tail_is_detected(
        self, repo: Path
    ) -> None:
        _stub(arm_exit=1, arm_stdout="not json", arm_stderr=f"x {FREEZE_PREFIX} y")
        block = _arm(repo).block
        assert block is not None
        assert "cw worktree changelog-sync" in block.details

    def test_exit_one_without_json_falls_back_to_the_stderr_tail(
        self, repo: Path
    ) -> None:
        _stub(arm_exit=1, arm_stdout="", arm_stderr="gh exploded")
        block = _arm(repo).block
        assert block is not None
        assert "gh_stderr: gh exploded" in block.details

    def test_exit_three_ships_unarmed_without_a_block(self, repo: Path) -> None:
        _stub(arm_exit=3, arm_stdout=json.dumps({"status": "auto_merge_false"}))
        assert _arm(repo) == ArmResult(armed=False, block=None)

    @pytest.mark.parametrize("code", [2, 4, 99])
    def test_other_codes_are_an_invocation_error_block(
        self, repo: Path, code: int
    ) -> None:
        _stub(arm_exit=code, arm_stderr="bad args")
        block = _arm(repo).block
        assert block is not None
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is False
        assert f"invocation error (exit {code}, not a gh failure)" in block.details
        assert "bad args" in block.details
        assert block.pr_info == _PR_INFO

    def test_a_missing_script_is_automerge_not_armed(self, repo: Path) -> None:
        result = _arm(repo)
        assert result.armed is False
        block = result.block
        assert block is not None
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is False
        assert "prep_pr_finalize.py" in block.details

    def test_an_arm_that_never_finishes_is_retryable_unavailable(
        self, repo: Path
    ) -> None:
        _stub()
        outcome = ArmOutcome(returncode=None, status="", stderr_tail="timed out")
        with patch("cw.stage_verification.finalize_arm._run_arm", return_value=outcome):
            block = _arm(repo).block
        assert block is not None
        assert block.reason == "operator_unavailable"
        assert block.retry_eligible is True
        assert "timed out" in block.details

    def test_cw_never_runs_gh_pr_merge_itself(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gh = FakeGhCli().install(monkeypatch)
        _stub(arm_exit=0)
        _arm(repo)
        check_automerge_allowed(repo, _PR_INFO)
        assert gh.calls == []


# --- verification -------------------------------------------------------------


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGhCli:
    return FakeGhCli().install(monkeypatch)


def _head(
    gh: FakeGhCli,
    *,
    state: str = "OPEN",
    oid: str = _HEAD,
    armed: bool = True,
) -> None:
    gh.reply(
        "pr",
        "view",
        _URL,
        stdout=json.dumps(
            {
                "headRefName": "dev/42",
                "headRefOid": oid,
                "baseRefName": "main",
                "state": state,
                "autoMergeRequest": {"mergeMethod": "SQUASH"} if armed else None,
            }
        ),
    )


def _checks(gh: FakeGhCli, failing: tuple[str, ...] = ()) -> None:
    gh.reply(
        "pr",
        "checks",
        _URL,
        returncode=1 if failing else 0,
        stdout=json.dumps(
            [
                {"name": name, "workflow": "ci", "bucket": "fail", "link": ""}
                for name in failing
            ]
            + [{"name": "ok", "workflow": "ci", "bucket": "pass", "link": ""}]
        ),
    )


def _verify(
    repo: Path, *, armed_claim: bool = True
) -> tuple[FinalizeBlock | None, list[str]]:
    return verify_pr_state(
        repo,
        pr_url=_URL,
        head_sha=_HEAD,
        armed_claim=armed_claim,
        pr_info=_PR_INFO,
    )


class TestVerifyPrState:
    def test_the_verified_states_are_the_shared_pr_constants(self) -> None:
        """#3550: the PR states come from ``stage_verification.finalize_pr``."""
        assert {PR_OPEN, PR_MERGED} == _VERIFIED_STATES

    def test_an_armed_open_pr_with_green_checks_verifies(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh)
        _checks(gh)
        assert _verify(repo) == (None, [])
        heads = [a for a in gh.argvs() if a[3:5] == [_URL, "--json"] and a[2] == "view"]
        assert heads[0][5] == _HEAD_FIELDS

    def test_an_unarmed_claim_matches_an_unarmed_pr(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh, armed=False)
        _checks(gh)
        assert _verify(repo, armed_claim=False) == (None, [])

    def test_an_unreadable_pr_is_retryable_unavailable(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        gh.reply("pr", "view", returncode=1)
        block, friction = _verify(repo)
        assert block is not None
        assert block.reason == "operator_unavailable"
        assert block.retry_eligible is True
        assert friction == []

    @pytest.mark.parametrize("state", ["CLOSED", "DRAFT"])
    def test_a_state_other_than_open_or_merged_blocks(
        self, repo: Path, gh: FakeGhCli, state: str
    ) -> None:
        _head(gh, state=state)
        block, _ = _verify(repo)
        assert block is not None
        assert block.reason == "external_state_block"
        assert block.retry_eligible is True
        assert state in block.details

    def test_a_merged_pr_verifies_whatever_the_armed_flag(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh, state="MERGED", armed=False)
        _checks(gh)
        assert _verify(repo, armed_claim=True) == (None, [])

    def test_a_head_oid_mismatch_blocks(self, repo: Path, gh: FakeGhCli) -> None:
        _head(gh, oid="b" * 40)
        block, _ = _verify(repo)
        assert block is not None
        assert block.reason == "external_state_block"
        assert block.retry_eligible is True
        assert "b" * 40 in block.details

    @pytest.mark.parametrize(("armed", "claim"), [(False, True), (True, False)])
    def test_an_armed_flag_that_contradicts_the_claim_blocks(
        self, repo: Path, gh: FakeGhCli, armed: bool, claim: bool
    ) -> None:
        _head(gh, armed=armed)
        block, _ = _verify(repo, armed_claim=claim)
        assert block is not None
        assert block.reason == "automerge_not_armed"
        assert block.retry_eligible is True
        assert f"auto_merge_armed={armed}" in block.details
        assert block.pr_info == _PR_INFO

    def test_unreadable_checks_are_unverifiable_ci(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh)
        gh.reply("pr", "checks", returncode=4, stderr="HTTP 502")
        block, friction = _verify(repo)
        assert block is not None
        assert block.reason == "operator_unavailable"
        assert block.retry_eligible is True
        assert "CI unverifiable" in block.details
        assert friction == []

    def test_an_empty_failing_list_passes_cleanly(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh)
        gh.reply("pr", "checks", stdout="[]")
        assert _verify(repo) == (None, [])

    def test_no_required_checks_reported_passes_cleanly(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh)
        gh.reply(
            "pr",
            "checks",
            returncode=1,
            stderr="no required checks reported on the 'dev/42' branch",
        )
        assert _verify(repo) == (None, [])

    def test_failing_required_checks_are_friction_not_a_block(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh)
        _checks(gh, failing=("lint", "unit"))
        block, friction = _verify(repo)
        assert block is None
        assert friction == [FAILING_CHECKS_PREFIX + "lint, unit"]

    def test_reads_address_the_pr_by_the_bound_url(
        self, repo: Path, gh: FakeGhCli
    ) -> None:
        _head(gh)
        _checks(gh)
        _verify(repo)
        assert all(_URL in argv for argv in gh.argvs())
        assert gh.records[0].cwd == repo


class TestPrConflictingHint:
    """``_refusal`` adds the conflict recovery hint for ``pr_conflicting:`` (#3861)."""

    _INFO: ClassVar[dict[str, object]] = {"number": 9}

    def test_pr_conflicting_text_is_carried_verbatim_with_a_hedged_hint(self) -> None:
        gh = (
            f"{PR_CONFLICTING_PREFIX} GitHub reports this PR as conflicting with"
            " origin/epic/1 (mergeable=CONFLICTING, mergeStateStatus=DIRTY); the"
            " conflict, not branch protection, is the likely cause of the refusal."
            " gh said: boom"
        )
        block = _refusal(gh, "", self._INFO)
        assert block.details.startswith(f"arm-automerge failed; gh_stderr: {gh}")
        assert "GitHub reports the PR conflicting" in block.details
        assert "--union-conflict" in block.details
        fetch = block.details.index("`git fetch origin <base>`")
        assert fetch < block.details.index("`cw worktree changelog-sync --base <base>")
        assert "because of the conflict" not in block.details
        assert block.retry_eligible is True

    def test_freeze_refusal_gets_no_conflict_hint(self) -> None:
        block = _refusal("changelog_merge_freeze: frozen", "", self._INFO)
        assert "GitHub reports the PR conflicting" not in block.details
        assert "CHANGELOG merge freeze" in block.details

    def test_plain_refusal_gets_no_hint(self) -> None:
        block = _refusal("GraphQL: not mergeable", "", self._INFO)
        assert (
            block.details == "arm-automerge failed; gh_stderr: GraphQL: not mergeable"
        )


# --- adopted draft PR ready (#3542) ---------------------------------------------


def _ready_reply(
    *, status: str, flipped: bool, gh_exit_code: int | None, gh_stderr: str
) -> str:
    """A ``ReadyResult.to_dict()`` reply (``prep_pr_finalize.py``'s own shape)."""
    return json.dumps(
        {
            "pr_number": 7,
            "status": status,
            "flipped": flipped,
            "gh_exit_code": gh_exit_code,
            "gh_stderr": gh_stderr,
            "detail": "",
        }
    )


class TestMarkAdoptedReady:
    def test_an_already_ready_pr_passes_without_friction(self, repo: Path) -> None:
        stub = _stub()
        assert mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO) == (None, [])
        assert stub.calls() == [["ready", "7", "--repo-path", str(repo)]]

    def test_a_flipped_draft_is_friction(self, repo: Path) -> None:
        _stub(
            ready_stdout=_ready_reply(
                status="ready", flipped=True, gh_exit_code=0, gh_stderr=""
            )
        )
        block, friction = mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO)
        assert block is None
        assert friction == [DRAFT_FLIPPED_FRICTION]
        assert DRAFT_FLIPPED_FRICTION == "draft_flipped_ready"

    def test_a_failure_quotes_gh_stderr(self, repo: Path) -> None:
        _stub(
            ready_exit=1,
            ready_stdout=_ready_reply(
                status="failed",
                flipped=True,
                gh_exit_code=1,
                gh_stderr="GraphQL: Resource not accessible by integration",
            ),
        )
        block, friction = mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO)
        assert block is not None
        assert block.reason == "agent_block"
        assert block.retry_eligible is True
        assert block.pr_info == _PR_INFO
        assert block.details == (
            "adopted draft PR #7 could not be marked ready: GraphQL: Resource not "
            "accessible by integration"
        )
        assert friction == []

    @pytest.mark.parametrize("stdout", ["not json", ""])
    def test_an_empty_gh_stderr_or_unreadable_output_quotes_the_raw_output(
        self, repo: Path, stdout: str
    ) -> None:
        reply = (
            _ready_reply(
                status="failed", flipped=False, gh_exit_code=None, gh_stderr=""
            )
            if stdout == ""
            else stdout
        )
        _stub(ready_exit=1, ready_stdout=reply)
        block, _ = mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO)
        assert block is not None
        assert block.details.startswith(
            "adopted draft PR #7 could not be marked ready: "
        )
        assert block.details.removeprefix(
            "adopted draft PR #7 could not be marked ready: "
        ).strip()

    @pytest.mark.parametrize("pad", [0, 200])
    def test_a_secret_straddling_the_cut_never_reaches_the_details(
        self, repo: Path, pad: int
    ) -> None:
        # The assignment's name lies before the last 500 characters, its value
        # inside them.
        _stub(ready_exit=1, ready_stdout=f"{'x' * pad} password={'qz' * 300}")
        block, _ = mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO)
        assert block is not None
        assert "qzqz" not in block.details

    def test_no_script_is_agent_block(self, repo: Path) -> None:
        block, _ = mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO)
        assert block is not None
        assert block.reason == "agent_block"
        assert "prep_pr_finalize.py" in block.details

    @pytest.mark.parametrize(
        "error", [OSError("boom"), subprocess.TimeoutExpired("ready", 60)]
    )
    def test_a_call_that_does_not_finish_is_retryable_unavailable(
        self, repo: Path, error: BaseException
    ) -> None:
        _stub()
        with patch(
            "cw.stage_verification.finalize_arm.subprocess.run", side_effect=error
        ):
            block, _ = mark_adopted_ready(repo, pr_number=7, pr_info=_PR_INFO)
        assert block is not None
        assert block.reason == "operator_unavailable"
        assert block.retry_eligible is True


class TestArmGhStderr:
    """The refusal's JSON ``gh_stderr`` is exposed for the arm-time repairs (#3939)."""

    def test_exit_one_exposes_the_json_gh_stderr(self, repo: Path) -> None:
        text = f"{FREEZE_PREFIX} x"
        _stub(
            arm_exit=1, arm_stdout=json.dumps({"status": "failed", "gh_stderr": text})
        )
        assert _arm(repo).gh_stderr == text

    def test_a_non_json_refusal_exposes_no_gh_stderr(self, repo: Path) -> None:
        _stub(arm_exit=1, arm_stdout="not json", arm_stderr=f"{FREEZE_PREFIX} x")
        result = _arm(repo)
        assert result.gh_stderr == ""
        assert result.block is not None
        assert "changelog-sync" in result.block.details


@pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
def test_refusal_posts_withheld_or_redacted_text(secret: str, marker: str) -> None:
    block = _refusal(secret, "", {})
    assert CUT_LEAK_MARKER not in block.details
    assert marker in block.details


class TestArmRefusalRedaction:
    """The exit-1 refusal posts redacted text; classification reads the raw text."""

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_a_secret_in_the_json_gh_stderr_never_reaches_the_details(
        self, repo: Path, secret: str, marker: str
    ) -> None:
        # Only the ``_refusal`` fix turns this green: the stub's JSON ``gh_stderr``
        # is posted verbatim today and ``_tail`` is not on this path.
        _stub(arm_exit=1, arm_stdout=json.dumps({"gh_stderr": secret}))
        block = _arm(repo).block
        assert block is not None
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details

    @pytest.mark.parametrize(
        ("prefix", "hint"),
        [
            pytest.param(
                FREEZE_PREFIX, "cw worktree changelog-sync", id="changelog-freeze"
            ),
            pytest.param(
                PR_CONFLICTING_PREFIX,
                "GitHub reports the PR conflicting",
                id="pr-conflicting",
            ),
        ],
    )
    def test_classification_keeps_its_hint_while_gh_stderr_stays_raw(
        self, repo: Path, prefix: str, hint: str
    ) -> None:
        # The marker shares its line with a secret assignment, so the posted copy
        # withholds that line: the hint can only come from the raw classification.
        text = f"{prefix} refused: password = synthetic-pw\nsecond line"
        _stub(arm_exit=1, arm_stdout=json.dumps({"gh_stderr": text}))
        result = _arm(repo)
        assert result.block is not None
        assert hint in result.block.details
        assert "synthetic-pw" not in result.block.details
        assert result.gh_stderr == text

    def test_fallback_stderr_keeps_the_freeze_hint_when_its_line_holds_a_secret(
        self, repo: Path
    ) -> None:
        # Exit 1 with no JSON: the posted tail withholds the whole line, which holds
        # the freeze marker. The hint must still come from the raw stderr (#4043).
        line = f"{FREEZE_PREFIX} refused: password = synthetic-pw"
        _stub(arm_exit=1, arm_stdout="not json", arm_stderr=line)
        block = _arm(repo).block
        assert block is not None
        assert "cw worktree changelog-sync" in block.details
        assert "synthetic-pw" not in block.details
        assert WITHHELD in block.details

    def test_a_tail_fallback_secret_is_withheld(self) -> None:
        block = _refusal("", "token:\nsynthetic-pw", {})
        assert "synthetic-pw" not in block.details
        assert WITHHELD in block.details

    def test_a_500_character_secret_free_gh_stderr_posts_byte_identically(
        self,
    ) -> None:
        # Pins ``max_line_chars=POSTED_TEXT_MAX_CHARS``: the 120-character default
        # per-line cap would cut this refusal.
        text = "g" * 500
        block = _refusal(text, "", {})
        assert block.details == f"arm-automerge failed; gh_stderr: {text}"


class TestArmTailSeams:
    """The ``repair_git._tail`` seams in ``arm()``: only the ``_tail`` fix is green."""

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_an_invocation_error_stderr_secret_is_redacted(
        self, repo: Path, secret: str, marker: str
    ) -> None:
        _stub(arm_exit=2, arm_stdout="not json", arm_stderr=secret)
        block = _arm(repo).block
        assert block is not None
        assert "invocation error" in block.details
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_a_did_not_finish_exception_secret_is_redacted(
        self, repo: Path, secret: str, marker: str
    ) -> None:
        _stub()
        error = OSError("cannot run: " + secret)
        with patch(
            "cw.reconcile.review_recipes.repair_git.subprocess.run", side_effect=error
        ):
            block = _arm(repo).block
        assert block is not None
        assert "did not finish" in block.details
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details

    @pytest.mark.parametrize("secret", NEXT_LINE_SECRET_CASES)
    def test_the_check_path_withholds_a_next_line_value(
        self, repo: Path, secret: str
    ) -> None:
        _stub(check_exit=2, check_stderr=secret)
        block = _blocked(check_automerge_allowed(repo, _PR_INFO))
        assert NEXT_LINE_VALUE not in block.details


class TestRepairGitTail:
    """``repair_git._tail`` withholds, redacts, collapses, then cuts (#4043)."""

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_a_secret_straddling_the_cut_is_withheld_or_redacted(
        self, secret: str, marker: str
    ) -> None:
        out = _tail(secret)
        assert CUT_LEAK_MARKER not in out
        assert marker in out

    @pytest.mark.parametrize("text", NEXT_LINE_SECRET_CASES)
    def test_a_next_line_value_is_withheld(self, text: str) -> None:
        out = _tail(text)
        assert NEXT_LINE_VALUE not in out
        assert WITHHELD in out

    def test_a_spaced_assignment_is_withheld(self) -> None:
        # ``redact`` alone misses ``password = value``: only withholding catches it.
        out = _tail("password = synthetic-pw")
        assert NEXT_LINE_VALUE not in out
        assert out == WITHHELD

    def test_withholding_runs_before_the_whitespace_collapse(self) -> None:
        # Collapsed first, the blank line and newlines between ``token:`` and the
        # value would be gone and no per-line check could see the value as a line.
        out = _tail("ok\ntoken:\n\nsynthetic-pw\nnext")
        assert NEXT_LINE_VALUE not in out
        assert out.endswith("next")

    def test_a_long_benign_input_is_cut_to_the_tail_cap(self) -> None:
        out = _tail("x " * 1000 + "\npassword = y")
        assert len(out) <= 300
        assert "password = y" not in out
        assert WITHHELD in out

    def test_a_long_line_ending_in_a_secret_is_withheld_whole(self) -> None:
        out = _tail("x " * 1000 + "password = y")
        assert len(out) <= 300
        assert "password" not in out
