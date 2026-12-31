"""Guard tests: the clean-mode review convergence prose agrees across the
command files, contract docs, skills and runbook (#2787).

Pure-markdown assertions in the style of
``test_reviewed_sha_capture_contract_docs.py``. The state machine itself is
tested in Python (``tests/test_review_convergence_*.py``,
``tests/test_cli_review_converge.py``); this file pins only what the prose
promises the CLI, so a later edit cannot drop a fail-closed branch, reorder a
step the engine depends on, or let a reason list go stale. One test is not
markdown-only: it executes the step 3.5 and 3.6 fences against the real CLI.

The load-bearing contracts:

- ``check-voided`` runs before ``converge suppress`` and ``record-round``;
- exit 0 from ``cw review confirm`` is a verdict, never a clean signal, and
  ``result_blocker_reason`` is read before the first confirm ``record-round``;
- only confirm exit 3 maps to the uncharged ``confirm_backend_unavailable``;
- independent confirmation runs in a detached cw-managed job, with foreground polls;
- finalize Step 4.0b stays outside the slice ``tests/test_stage.py`` reads;
- every reason list that enumerates the operator-unavailable reasons names
  ``confirm_backend_unavailable``.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from cw.cli.review import confirm as confirm_cli
from cw.dev_queue.gates import (
    APPROVAL_PARK_FRICTION_PREFIX,
    STALE_TIP_FRICTION_PREFIX,
)
from cw.review_convergence import CONFIRM_FAILURE_CAUSES
from tests._cli_review_helpers import _accepted_payload, _verdict_payload
from tests._review_approval_helpers import real_cw_bin
from tests._review_convergence_helpers import (
    enter_converge_repo,
    fresh_ledger,
    write_ledger,
)
from tests._shared.git_repos import _clean_git_env
from tests._shared.skip_markers import requires_jq
from tests._shared.workflow_text import (
    _bash_fences,
    _cmd,
    _section_between,
    changelog_entry,
    changelog_text,
)
from tests.test_auto_dev_preflight_resolutions import _after

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT = Path(__file__).resolve().parent.parent

REVIEW = "auto-dev-review.md"
APPENDIX = "auto-dev-review-appendix.md"
PREP_PR = "prep-pr.md"
FINALIZE = "auto-dev-finalize.md"
AUTO_DEV = "auto-dev.md"

ERROR_RULE = "`converge config` error rule"
BLOCKED_TOKENS = (
    "stage3_review",
    '"agent_block"',
    "`dispatch_refusal`",
)
NEW_REASONS = ("review_not_converging", "confirm_backend_unavailable")
NEW_REVIEW_FIELDS = (
    "convergence_mode",
    "rounds_run",
    "converged",
    "final_round_clean_sha",
    "confirm_backend",
)
STOPS = ("no_progress", "oscillation", "max_cycles", "operator_action")
FORBIDDEN_TOKENS = (
    "confirm_round_skipped",
    "convergence_config_fallback",
    "fallback:no_ticket_id",
)
DOC_FILES = (
    ".claude/commands/auto-dev-review.md",
    ".claude/commands/auto-dev-review-appendix.md",
    ".claude/commands/prep-pr.md",
    ".claude/commands/auto-dev-finalize.md",
    ".claude/commands/auto-dev.md",
    ".claude/skills/cw-orchestration/SKILL.md",
    ".claude/skills/cw-queue-peek/SKILL.md",
    ".claude/skills/orchestrate-sprint/SKILL.md",
    "docs/headless-contract.md",
    "docs/dispatch-runbook.md",
    "docs/events.md",
    "config/CONFIG_REFERENCE.md",
    "src/cw/data/GUIDE.md",
)
#: What the codex-lane Claude confirm prompt carries besides the diff (#2791),
#: as ``_prepare_review_pass`` builds it. The CHANGELOG entry, the
#: CONFIG_REFERENCE ``review`` row and the runbook's "Which backend runs"
#: bullet all state it word for word.
CONFIRM_PROMPT_PAYLOAD = (
    "the approved plan (`.cw/plan.md`), the ticket title and body, the ticket's "
    "comments (every comment the pipeline did not post itself, fetched live from "
    "the tracker), the finding dispositions an operator already settled, and the "
    "repo's review configuration (reviewer agent specs, `.claude/review-extras.md`, "
    "the `CLAUDE.md` quality gates and ruff settings)"
)
BACKEND_UNAVAILABLE_HEADLINE = (
    "`confirm_backend_unavailable` is uncharged, so verify the backend is restored "
    "before requeueing or draining."
)


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _confirm_section() -> str:
    content = _cmd(REVIEW)
    start = content.index("### Clean-mode confirm round and exits")
    end = content.index("### Step 3c: Verify the `fixed` claims")
    return content[start:end]


def _bullet(section: str, lead: str) -> str:
    """The ``- **<lead>**`` bullet of *section*, continuation lines included."""
    start = section.index(f"- **{lead}")
    nxt = section.find("\n- ", start + 1)
    return section[start : nxt if nxt != -1 else len(section)]


def _step_40b() -> str:
    content = _cmd(FINALIZE)
    start = content.index("### Step 4.0b:")
    end = content.index("### Step 4a: Merge Gate Check")
    return content[start:end]


def _step_40() -> str:
    content = _cmd(FINALIZE)
    start = content.index("### Step 4.0: Large-Tier Review Approval Check")
    end = content.index("### Step 4.0b:")
    return content[start:end]


def _fences(section: str, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", section, flags=re.DOTALL)


# --- core doc: auto-dev-review.md ---------------------------------------------


def test_core_names_converge_and_sparse_skip_never_fires_in_clean_mode() -> None:
    content = _cmd(REVIEW)
    assert "cw review converge" in content
    assert "the sparse-feedback skip never fires" in content
    assert "rereview_skipped_sparse" in content
    window = _after(content, "the sparse-feedback skip never fires", span=900)
    assert "full re-review" in window
    assert "git diff $DIFF_BASE...origin/<branch-name>" in window


def test_core_pins_the_diff_base_before_the_confirm_call() -> None:
    """#2800: the confirm fence re-pins the diff base before it runs the round."""
    [fence] = [
        b
        for b in _fences(_confirm_section(), "bash")
        if "cw review converge confirm-job" in b
    ]
    pin = fence.index(
        "cw review converge diff-base >.cw/diff-base.json 2>.cw/diff-base-stderr.txt"
    )
    call = fence.index("cw review converge confirm-job full")
    status = fence.index("DIFF_BASE_RC=$?")
    surfaced = fence.index('echo "DIFF_BASE_RC=$DIFF_BASE_RC"')
    assert pin < status < surfaced < call
    assert fence.index("""CLIENT="$(jq -r '.client' "$CW_CTX")\"""") < pin
    [else_branch] = re.findall(r"\nelse\n(.*?)\nfi\n", fence, flags=re.DOTALL)
    assert "tail -n 20 .cw/diff-base-stderr.txt" in else_branch
    assert fence.index("\nelse\n") > call
    assert "DIFF_BASE_RC" in _confirm_section().split(fence, 1)[1]


def test_core_loop_round_pins_the_diff_base_without_a_pipeline() -> None:
    """#2800: the pin's exit status is read directly, never through ``jq``."""
    content = _cmd(REVIEW)
    bullet = _after(content, "- `loop_round`:", span=900)
    [fence] = _fences(bullet, "bash")
    lines = [line.strip() for line in fence.splitlines()]
    pin = lines.index("cw review converge diff-base >.cw/diff-base.json")
    assert lines[pin + 1] == "DIFF_BASE_RC=$?"
    assert lines[pin + 2] == 'echo "DIFF_BASE_RC=$DIFF_BASE_RC"'
    assert lines[pin + 3] == 'DIFF_BASE="$(jq -r .diff_base .cw/diff-base.json)"'
    assert "prints `DIFF_BASE_RC=<n>`" in bullet
    assert "use `$DIFF_BASE`, not `$FORK_POINT`" in bullet


def test_core_clean_mode_consolidate_passes_the_diff_base() -> None:
    content = _cmd(REVIEW)
    clean_line = (
        "cw review consolidate --documents-from .cw/review-findings/ "
        '--base "$DIFF_BASE" "${PLAN_ARGS[@]}" -'
    )
    assert clean_line in content
    assert "`git diff $DIFF_BASE...$CHECKPOINT_3A_SHA` in clean mode" in content
    assert "`git diff $FORK_POINT...$CHECKPOINT_3A_SHA` in blocking mode" in content


def test_core_step_3a_clean_fence_diffs_from_the_pinned_base() -> None:
    """#2800: the Step 3a clean-mode diff fence re-derives and uses ``DIFF_BASE``."""
    content = _cmd(REVIEW)
    window = _after(content, "Clean mode (#2800) diffs from the pinned base", span=500)
    [fence] = _fences(window, "bash")
    fetch = fence.index("git fetch origin <branch-name>")
    derive = fence.index('DIFF_BASE="$(jq -r .diff_base .cw/diff-base.json)"')
    diff = fence.index("git diff $DIFF_BASE...origin/<branch-name>")
    assert fetch < derive < diff
    assert "$FORK_POINT" not in fence


def test_core_fix_loop_repins_the_diff_base_before_the_clean_re_review() -> None:
    """#2800: a fix cycle may merge ``origin/<default>``, so the re-review re-pins."""
    content = _cmd(REVIEW)
    window = _after(content, "the sparse-feedback skip never fires", span=1300)
    assert "Re-run `cw review converge diff-base` first" in window
    assert "running the `loop_round` bullet's pin fence again" in window
    assert "its redirect into `.cw/diff-base.json`" in window
    assert (
        "`.cw/diff-base.json`, not only the ledger, is what must be refreshed" in window
    )


def test_fix_dispatch_and_resume_contracts_are_pinned_in_review_docs() -> None:
    """A conflict parks; a base merge alone keeps a pending fix actionable."""
    review = _cmd(REVIEW)
    appendix = _cmd(APPENDIX)
    auto_dev = _cmd(AUTO_DEV)

    assert 'FORK_POINT="$(jq -r .fork_point .cw/review-convergence.json)"' in review
    assert "a merge-base recomputed after a base merge would reset the ledger" in review
    assert "fix_dispatch_merge_conflict" in review

    no_fix_commit = review[
        review.index("**No fix commit") : review.index("The fix-loop agent's prompt")
    ]
    assert "cw session list" in no_fix_commit
    assert "FIX_SESSIONS_RC" in no_fix_commit
    assert "- **None:** no fix agent ran." in no_fix_commit
    assert "- **One:** a failed cycle." in no_fix_commit
    assert "- **Two or more:** record nothing." in no_fix_commit
    assert "in place of the Step 3b gate" in no_fix_commit
    assert "two `stage.errored` events" in no_fix_commit
    assert 'cw event tail --since "$ROUND_AT" --json' in no_fix_commit

    assert "git log --no-merges $PRIOR_HEAD..HEAD ^origin/<base> --oneline" in review
    assert 'git commit --allow-empty --trailer \\"Auto-Dev-Fix-Cycle: <N>\\"' in review
    assert (
        "A pending `fix` stays `fix` while HEAD moved only by merges of `<base>`, "
        "hand-resolved ones included."
    ) in appendix
    assert "Two failure classes do not reach this fallback." in appendix
    assert (
        "for a conflict, first merge `<base>` in the worktree, commit and push"
        in appendix
    )
    assert "Two classes are exceptions." in auto_dev
    assert (
        "unless the dispatch parks the row (see *Fix-dispatch failures* below)"
        in auto_dev
    )


def test_core_orders_check_voided_before_suppress_before_record_round() -> None:
    content = _cmd(REVIEW)
    voided = content.index("cw review check-voided")
    suppress = content.index("cw review converge suppress")
    record = content.index("cw review converge record-round")
    assert voided < suppress < record
    confirm = _bullet(_confirm_section(), "0**")
    assert (
        confirm.index("check-voided")
        < confirm.index("converge suppress")
        < confirm.index("converge record-round` (payload `kind: confirm`)")
    )


@requires_jq
def test_documented_suppress_pipeline_runs_against_the_real_cli(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = _cmd(REVIEW)
    [voided] = _bash_fences(
        _section_between(content, "3.5. **Consult", "3.6. **Clean mode only")
    )
    [suppress] = _bash_fences(
        _section_between(content, "3.6. **Clean mode only", "4. On success")
    )
    worktree = enter_converge_repo(make_git_repo, tmp_path, monkeypatch)
    write_ledger(worktree, fresh_ledger())
    verdict = _verdict_payload(_accepted_payload())
    env = _clean_git_env()
    env["PATH"] = f"{real_cw_bin()}:{env['PATH']}"
    env["CHECK_VOIDED_INPUT"] = json.dumps({"verdict": verdict, "ticket_id": "T-3923"})
    # A session holding the bare verdict, as the old example assumed.
    env["CHECK_VOIDED_VERDICT"] = json.dumps(verdict)

    def run(fence: str) -> subprocess.CompletedProcess[str]:
        # One shell per fence: no shell state carries between Bash calls.
        return subprocess.run(
            ["bash", "-c", fence],
            cwd=worktree,
            env=env,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )

    checked = run(voided)
    assert checked.returncode == 0, checked.stderr
    assert json.loads(checked.stdout)["adjudications"] == []

    proc = run(suppress)
    assert proc.returncode == 0, proc.stderr
    output = json.loads(proc.stdout)
    assert output["suppressed"] == 0
    assert output["adjudications"] == []
    assert [a["finding"]["summary"] for a in output["verdict"]["accepted"]] == [
        "Bug here"
    ]

    # Consumed, so a later round that skips step 3.5's save cannot reuse it.
    assert not (worktree / ".cw" / "check-voided.json").exists()
    assert run(suppress).returncode != 0

    env["CHECK_VOIDED_INPUT"] = "{}"
    assert run(voided).returncode != 0


def test_core_sources_reviewed_sha_from_converge_finalize() -> None:
    content = _cmd(REVIEW)
    window = _after(content, "**Clean-mode `review` fields (#2787).**", span=700)
    assert "`review.reviewed_sha` is `final_round_clean_sha` in clean mode" in window
    assert (
        "`REVIEWED_SHA_FOR_SENTINEL` comes from its `final_round_clean_sha`" in content
    )


def test_core_head_not_origin_tip_is_not_cured_by_another_round() -> None:
    content = _cmd(REVIEW)
    window = _after(content, "If the `reason` is `head_not_origin_tip`", span=1300)
    assert "another review round cannot cure it" in window
    assert "re-run `converge finalize` once" in window
    assert '`blocker.reason: "agent_block"`' in window
    # #2910: a fetch failure follows the same rule.
    assert "`tip_check_fetch_failed`" in window


def test_core_names_the_new_reasons_and_status_stopped_branch() -> None:
    content = _cmd(REVIEW)
    for reason in NEW_REASONS:
        assert reason in content
    assert "- `stopped`:" in content
    assert "run no reviewer and record no round" in content


def test_confirm_step_derives_ticket_and_client_before_the_call() -> None:
    section = _confirm_section()
    jq_client = section.index("""CLIENT="$(jq -r '.client' "$CW_CTX")\"""")
    call = section.index(
        'cw review converge confirm-job full --ticket-id "$TICKET" -c "$CLIENT"'
    )
    assert jq_client < call


def test_confirm_exit_code_table_lists_every_exit() -> None:
    section = _confirm_section()
    for row in (
        "| 0 |",
        "| 3 |",
        "| 4 |",
        "| 2 |",
        "| 1 |",
        "| 75 |",
    ):
        assert row in section, row


def test_confirm_exit_zero_is_not_a_clean_signal() -> None:
    bullet = _bullet(_confirm_section(), "0**")
    assert "NEVER that it is clean" in bullet
    assert bullet.index("result_blocker_reason") < bullet.index(
        "record-round` (payload `kind: confirm`)"
    )
    for reason in (
        "codex_must_fix_findings",
        "scope_tier_unresolvable",
        "empty_diff_no_commits",
    ):
        assert reason in bullet
    mech = bullet[bullet.index("`codex_must_fix_mechanically_rejected`") :]
    assert "`review_blocked`" in mech
    assert "before `record-round`" in mech
    assert "Any other non-null `result_blocker_reason`" in bullet
    assert '"agent_block"' in bullet


def test_confirm_exit_three_alone_maps_to_backend_unavailable() -> None:
    section = _confirm_section()
    bullet = _bullet(section, "3**")
    assert "`confirm_backend_unavailable`" in bullet
    assert "Only exit 3 maps to `confirm_backend_unavailable`" in bullet
    assert "`stop_confirm_escalated`" in bullet
    assert "outside the uncharged class" in bullet
    assert "claim evidence" in bullet
    for needle in ("overrun", "124", "timeout"):
        assert needle not in bullet.lower(), needle
    assert not re.search(r"any non-zero exit[^.]*confirm_backend_unavailable", section)


def test_confirm_exit_four_is_an_agent_block_not_an_outage() -> None:
    bullet = _bullet(_confirm_section(), "4**")
    assert '"agent_block"' in bullet
    assert "discarded_findings" in bullet
    assert 'NOT "restore the backend"' in bullet
    assert "Do not run `converge confirm-failed`" in bullet


def test_confirm_exit_four_names_the_prompt_size_causes() -> None:
    """#2864: the exit-4 row and bullet carry the size causes and sharding."""
    section = _confirm_section()
    row = _row(section, "| 4 |")
    assert "`input_too_large`, `file_too_large`" in row
    assert (
        "the size keys `actual_chars`, `max_chars` and `file` appear when known" in row
    )
    bullet = _bullet(section, "4**")
    for needle in (
        "`actual_chars=<n> max_chars=<m>`",
        "the backend is not at fault",
        "one session per shard",
        'NOT "restore the backend"',
        "discarded_findings",
        '"agent_block"',
        "Do not run `converge confirm-failed`",
    ):
        assert needle in bullet, needle


def test_confirm_exit_four_names_the_unreadable_ticket() -> None:
    """#4702: one-session rounds read the ticket, and one that cannot is exit 4."""
    for section in (_confirm_section(), _cmd(APPENDIX)):
        row = _row(section, "| 4 |")
        assert "`plan_missing_context`" in row
        assert "`input_too_large`, `file_too_large`" in row
    contract = _row(
        _read("docs/headless-contract.md"), "| `confirm_backend_unavailable` |"
    )
    assert "`plan_missing_context`" in contract


def test_confirm_exit_zero_names_the_sharded_friction_line() -> None:
    bullet = _bullet(_confirm_section(), "0**")
    assert "confirm_round_sharded: round=<n> shards=<k> reviewed=<j>" in bullet


def test_clean_exit_audit_trail_names_the_sharded_friction_line() -> None:
    bullet = _bullet(_cmd(REVIEW), "Clean-exit audit trail")
    assert "`confirm_round_sharded: ...`" in bullet
    exit_zero = _bullet(_confirm_section(), "0**")
    assert "its `friction_lines` output" in exit_zero
    assert "`friction_highlights`; append nothing by hand" not in exit_zero


def test_exit_four_names_both_input_too_large_sources() -> None:
    bullet = _bullet(_confirm_section(), "4**")
    for needle in (
        "`CODEX_MAX_PROMPT_CHARS`",
        "real codex size rejection",
        "`file_too_large` means one changed file alone does not fit",
    ):
        assert needle in bullet, needle


def test_appendix_names_the_prompt_size_causes_and_shards() -> None:
    appendix = _cmd(APPENDIX)
    assert "`input_too_large`, `file_too_large`" in _row(appendix, "| 4 |")
    assert "per-directory shards" in appendix


def test_runbook_documents_confirm_prompt_size_rejections() -> None:
    runbook = _read("docs/dispatch-runbook.md")
    assert (
        "or is rejected for prompt size (`input_too_large`, `file_too_large`)"
        in runbook
    )
    paragraph = _after(runbook, "**Confirm prompt-size rejections (#2864).**", 1800)
    for needle in (
        "`input_too_large` has two sources",
        "a bare requeue re-sends the same prompts and fails identically",
        "a rendered shard prompt still over the planner's limit",
        "a real codex size rejection of a prompt the planner thought fit",
        "lowering that constant in code before the requeue, not the input",
        "other-family independence",
        "can fail on size too",
        "is not sharded",
    ):
        assert needle in paragraph, needle


def test_runbook_documents_lane_prompt_size_handling() -> None:
    """#2867: the lane paragraph follows the whole #2864 paragraph."""
    runbook = _read("docs/dispatch-runbook.md")
    confirm_at = runbook.index("**Confirm prompt-size rejections (#2864).**")
    lane_marker = "**Lane review prompt-size handling (#2867).**"
    lane_at = runbook.index(lane_marker)
    assert lane_at > runbook.index("the Claude backend is not sharded.", confirm_at)
    paragraph = _after(runbook, lane_marker, 1800)
    for needle in (
        "cycle-0 review (fix loop enabled or disabled)",
        "is sharded per directory and reviewed shard by shard",
        "parks before any codex call as `agent_block` with `retry_eligible: false`",
        "`file_too_large` naming the file, or `input_too_large`",
        "nothing was reviewed, truncated or retried",
        "A bare requeue fails identically",
        "A fix-loop re-review delta over the limit is sharded with the same planner",
        "naming the cycle, the cause, the file and the sizes",
    ):
        assert needle in paragraph, needle
    assert "Fix-loop re-review cycles are not sharded" not in paragraph


def test_runbook_documents_cycle_zero_coverage_gap() -> None:
    """#2880: the coverage-gap paragraph follows the #2867 lane paragraph."""
    runbook = _read("docs/dispatch-runbook.md")
    lane_at = runbook.index("**Lane review prompt-size handling (#2867).**")
    gap_marker = "**Cycle-0 coverage gap (#2880).**"
    assert runbook.index(gap_marker) > lane_at
    paragraph = _after(runbook, gap_marker, 1800)
    for needle in (
        "Cycle-0 coverage gap (#2880)",
        "`codex_review_partial`",
        "cannot clear",
        "cw dev-queue requeue <T> -c <C>",
    ):
        assert needle in paragraph, needle


def test_runbook_documents_rereview_delta_coverage_gap() -> None:
    """#2877: the delta coverage-gap paragraph follows the #2880 paragraph."""
    runbook = _read("docs/dispatch-runbook.md")
    cycle0_at = runbook.index("**Cycle-0 coverage gap (#2880).**")
    gap_marker = "**Re-review coverage gap (#2877).**"
    assert runbook.index(gap_marker) > cycle0_at
    paragraph = _after(runbook, gap_marker, 1800)
    for needle in (
        "`codex_review_partial`",
        "left part of its delta unread",
        "`codex_delta_coverage_gap`",
        "cw dev-queue requeue <T> -c <C>",
        "clean mode",
        "applies only to a would-be-clean round",
    ):
        assert needle in paragraph, needle


def test_headless_contract_names_the_lane_prompt_size_agent_block() -> None:
    row = _row(_read("docs/headless-contract.md"), "| `agent_block` |")
    for needle in (
        "cycle-0 review prompt that cannot be sharded",
        "(`file_too_large` or `input_too_large`)",
        "`retry_eligible: false`",
        "raised before any codex call (#2867)",
        "a fix-loop re-review delta that cannot be sharded",
        "names the cycle (#2877)",
        "a requeue restarts at cycle 0 over the whole diff",
    ):
        assert needle in row, needle


def test_headless_contract_counts_a_prompt_size_rejection_as_content_level() -> None:
    contract = _read("docs/headless-contract.md")
    assert (
        "(a prompt-size rejection, `input_too_large` or `file_too_large`, included)"
        in contract
    )
    row = _row(contract, "| `confirm_backend_unavailable` |")
    assert "a prompt-size rejection (`input_too_large`, `file_too_large`)" in row


def test_confirm_docstrings_name_the_prompt_size_causes() -> None:
    module_doc = confirm_cli.__doc__ or ""
    command_doc = confirm_cli.review_confirm.help or ""
    for cause in ("input_too_large", "file_too_large", "plan_missing_context"):
        assert cause in module_doc, cause
        assert cause in command_doc, cause
        # Content-level exit-4 causes, never the exit-3 outage vocabulary.
        assert cause not in CONFIRM_FAILURE_CAUSES, cause


def test_confirm_exit_two_is_never_recorded_as_an_outage() -> None:
    bullet = _bullet(_confirm_section(), "2**")
    assert "never report it as `confirm_backend_unavailable`" in bullet
    assert "Record nothing on the ledger" in bullet


def test_confirm_exit_three_causes_match_the_vocabulary() -> None:
    """The exit-3 table row and the CLI docstring name every cause (#2817)."""
    row = next(
        line for line in _confirm_section().splitlines() if line.startswith("| 3 |")
    )
    module_doc = confirm_cli.__doc__ or ""
    for cause in CONFIRM_FAILURE_CAUSES:
        assert f"`{cause}`" in row, cause
        assert cause in module_doc, cause


def test_confirm_anything_else_blocks_and_never_continues_as_clean() -> None:
    bullet = _bullet(_confirm_section(), "Anything else**")
    assert "Do not continue as clean" in bullet
    assert '"agent_block"' in bullet
    assert "confirm_invocation_error" in bullet


def test_record_round_failures_take_agent_block_and_name_friction_lines() -> None:
    content = _cmd(REVIEW)
    window = _after(content, "- **Any other non-zero `record-round` exit**", span=2200)
    assert '"agent_block"' in window
    assert "do not continue as clean" in window
    assert "nothing" in window
    for friction in (
        "convergence_unread_findings",
        "convergence_failed_role",
        "convergence_record_round_failed",
    ):
        assert friction in window


def test_confirm_waits_on_a_durable_job_from_foreground_polls() -> None:
    section = _confirm_section()
    guard = section[section.index("**Bash call guard (R23).**") :]
    guard = guard[: guard.index("\n\n")]
    for needle in (
        "Exit 75 means pending",
        "`--job-id <id>`",
        "fresh foreground",
        "no deadline",
    ):
        assert needle in guard
    [fence] = _fences(section, "bash")
    assert "cw review converge confirm-job full" in fence
    assert "CONFIRM_JOB_ID=" in fence
    assert "timeout " not in fence


def test_interrupted_or_stale_job_is_an_invocation_fault() -> None:
    section = _confirm_section()
    assert (
        "terminal exit 1 for an interrupted or stale job is an invocation fault"
        in section
    )
    bullet = _bullet(section, "Anything else")
    assert '"agent_block"' in bullet
    assert "do not record a confirm failure" in bullet
    assert "Do not continue as clean" in bullet


def test_core_states_the_config_error_rule_once_and_others_cite_it() -> None:
    content = _cmd(REVIEW)
    assert content.count("**The `converge config` error rule (#2787).**") == 1
    assert "`convergence_config_error: exit=<n>`" in content
    assert "treated as blocking" in content
    assert "`jq -r '.review.convergence // empty' .claude/cw-context.json" in content
    for name in (AUTO_DEV, PREP_PR, FINALIZE):
        assert ERROR_RULE in _cmd(name), name
    assert ERROR_RULE in _step_40b()


def test_core_points_to_the_appendix_section_from_a_trigger_sentence() -> None:
    content = _cmd(REVIEW)
    window = _after(content, "**Clean-mode head (#2787).**", span=2800)
    assert "auto-dev-review-appendix.md" in window
    assert "Clean-mode convergence: ledger, rounds, and stop conditions" in window
    assert "Read it now" in window


# --- appendix and other command files -----------------------------------------


def test_appendix_has_the_section_and_the_stop_release_table() -> None:
    content = _cmd(APPENDIX)
    heading = "## Clean-mode convergence: ledger, rounds, and stop conditions"
    section = content[content.index(heading) :]
    assert "**Stop-release table.**" in section
    for stop in STOPS:
        assert f"| `{stop}` |" in section, stop
    assert "cw review converge operator-settle" in section
    row = section[section.index("| `no_progress` |") :].split("\n", 1)[0]
    assert "terminal, no other release" in row
    assert "Only a commit releases `no_progress`" in section


def test_appendix_states_the_no_progress_noise_floor() -> None:
    content = _cmd(APPENDIX)
    assert "`STALL_NOISE_FLOOR`" in content
    assert "is a loop still fixing small items, not a stall" in content
    models = (ROOT / "src/cw/review_convergence/_models.py").read_text(encoding="utf-8")
    assert "STALL_NOISE_FLOOR = 1" in models


def test_prep_pr_states_clean_precedence_and_no_confirm_round() -> None:
    content = _cmd(PREP_PR)
    assert (
        "otherwise `cw review converge config`'s clean-mode `max_cycles`, otherwise 3"
        in content
    )
    assert "`/prep-pr` runs none" in content
    assert "`/prep-pr` ignores `converge config`'s `dispatch_refusal`" in content
    assert "init --no-confirm" in content
    assert ERROR_RULE in content


def test_finalize_step_40b_is_strict_and_fetches_through_verify_tip() -> None:
    section = _step_40b()
    assert "cw review converge verify-tip" in section
    assert "any non-merge commit after the last clean round" in section
    assert (
        "A merge of `origin/<default-branch>` that git itself would not write"
    ) in section
    assert "passes no `--default-branch`" in section
    assert "`verify-tip` runs the fetch of `origin/<branch>` itself" in section
    assert "fails closed" in section
    assert "`review_tip_check: stale`" in section
    assert "git fetch" not in section
    assert "converge config" in section


def test_finalize_step_40b_states_the_default_merge_tolerance() -> None:
    """#2979: a clean merge of the default branch never parks, overlap or not."""
    section = _step_40b()
    for needle in (
        "`review.default_merge_tolerance`",
        "`default_merge_tolerated: true`",
        "`review_tip_check: default_merge_tolerated`",
        "whatever files it touches and on every loop backend",
    ):
        assert needle in section, needle
    for retired in ("`CHANGELOG.md`", "`merge_gate_ignore_paths`"):
        assert retired not in section, retired
    cost = _after(section, "**Accepted cost.**", span=900)
    assert "Step 4c.5 conflict-resolution merge" in cost
    assert "`/prep-pr` commit" in cost
    assert "normal full review round" in cost
    assert "#2980" in cost
    assert "delta-confirm" in cost
    assert "a merge of `origin/<default-branch>` included" not in section
    assert "are commits after the last clean round" not in section


def test_the_tip_tolerance_reaches_the_other_docs() -> None:
    """#2979: the clean-merge rule, not the file-overlap rule, in every doc."""
    appendix = _cmd(APPENDIX)
    stale = _after(appendix, "**Stale ledgers and the final tip.**", span=2400)
    assert "any non-merge commit after the last clean round" in stale
    assert "`review.default_merge_tolerance: false`" in stale
    assert "that git itself would not write" in stale
    assert "whatever files it touches and whatever the loop backend" in stale
    assert "#2980" in stale
    assert "delta_confirm_eligible" in stale
    assert "touches a file of the branch's own diff" not in stale
    assert "review_tip_check: default_merge_tolerated" in _cmd(REVIEW)
    runbook = _read("docs/dispatch-runbook.md")
    note = _after(runbook, "#### Default-branch merge policy (#2979)", span=9000)
    for needle in (
        "default_merge_tolerance",
        "default_merge_tolerated",
        "merge=union",
        "there is no exempt path list",
    ):
        assert needle in note, needle
    reference = _read("config/CONFIG_REFERENCE.md")
    row = reference[reference.index("| `review` | ReviewConfig |") :].split("\n", 1)[0]
    assert "default_merge_tolerance" in row
    assert "git itself would have written it" in row
    ignore_row = reference[reference.index("| `merge_gate_ignore_paths` |") :].split(
        "\n", 1
    )[0]
    assert "The clean-mode tip rule does not read this list" in ignore_row
    assert "not counted as touched by the tip-rule tolerance" not in ignore_row


def test_the_runbook_states_init_shares_the_verify_tip_predicate() -> None:
    runbook = _read("docs/dispatch-runbook.md")
    section = runbook[
        runbook.index("#### Default-branch merge policy (#2979)") : runbook.index(
            "#### Codex-lane clean mode (#2791)"
        )
    ]
    for needle in (
        "(#2861)",
        "share the one predicate",
        "`review_artifacts_stale`",
        "`default_merge_tolerated: true`",
        "`review.default_merge_tolerance: false`",
        "for every loop backend",
        "the claude-native allow-list is gone",
        "not tamper-proof",
    ):
        assert needle in section, needle
    for retired in (
        "deliberately stricter than `verify-tip`",
        "tolerated-move marker",
        "they tolerate a claude-native ledger only",
        "The codex lane stays strict on those three paths",
        "**Delta confirm round (#2918).**",
    ):
        assert retired not in section, retired


def test_finalize_step_40b_respects_the_stage_test_slice() -> None:
    step40 = _step_40()
    assert len(_fences(step40, "json")) >= 1
    section = _step_40b()
    assert _fences(section, "json") == []
    for block in _fences(section, "bash"):
        assert "REVIEW_APPROVAL_RECORDED" not in block
    assert _cmd(FINALIZE).index("### Step 4.0b:") > _cmd(FINALIZE).index(
        "### Step 4.0: Large"
    )


def test_finalize_step_40b_park_carries_the_resolved_tier() -> None:
    """#2911: the 4.0b park no longer flips a small ticket to the large tier."""
    section = _step_40b()
    assert '`scope.tier: "large"` for every token' not in section
    assert "the Step 4.0 resolved tier" in section
    assert "`SCOPE_TIER`" in section
    assert "fails closed to `large`" in section


def test_finalize_step_40b_overrides_exactly_two_template_fields() -> None:
    """#2911: 4.0b replaces the template's friction list, so the inherited
    ``review_approval_park:`` line cannot defeat cw's stale-tip release."""
    section = _step_40b()
    assert "overriding exactly two of its fields" in section
    # #2910: a fetch failure overrides a third, its release.
    assert "plus a third for `tip_check_fetch_failed`" in section
    assert "1. `scope.tier`:" in section
    assert "2. `friction_highlights`: replaced wholesale" in section
    assert '3. `next_actions`: `["requeue_stage_finalize"]`' in section
    assert "It carries no `review_approval_park:` entry" in section
    assert "fails closed to the operator-only release" in section


def test_finalize_step_40b_friction_token_names_the_reason() -> None:
    section = _step_40b()
    assert "`review_tip_check: stale`" in section
    assert "`review_tip_check: stale (" not in section
    assert "`(<reason>)`" in section
    for reason in (
        "commits_after_clean_round",
        "head_not_origin_tip",
        "no_clean_round",
        "tip_check_fetch_failed",
    ):
        assert f"`{reason}`" in section, reason
    # A finalize requeue releases only the #2910 fetch failure, never a stale
    # tip a review round must clear.
    assert section.count("--stage finalize") == 1
    release = _after(section, "For `tip_check_fetch_failed`", span=600)
    assert "--stage finalize" in release
    assert "requeue_stage_finalize" in release
    assert "to record approval for the current head" not in section


def test_finalize_step_40b_text_is_tied_to_the_gates_friction_constants() -> None:
    """#2911: cw's stale-tip detection reads these constants; rewording the doc
    without them would leave every other doc test green and break detection."""
    section = _step_40b()
    assert STALE_TIP_FRICTION_PREFIX in section
    # 4.0b never instructs emitting the approval-park line: every mention of its
    # prefix is one of the two sentences that say the 4.0b list omits it.
    marker = f"`{APPROVAL_PARK_FRICTION_PREFIX}`"
    mentions = section.count(APPROVAL_PARK_FRICTION_PREFIX)
    omissions = section.count(f"carries no {marker} entry") + section.count(
        f"cw reads any {marker} entry"
    )
    assert mentions == omissions


def test_finalize_blocking_mode_tolerance_sentence_is_byte_identical() -> None:
    content = _cmd(FINALIZE)
    assert (
        "no non-merge commit landed after it (other than commits already on "
        "`origin/<default-branch>`), and every merge commit after it has its "
        "non-first parents on `origin/<default-branch>`."
    ) in content
    assert "only when `cw review converge config` reports `clean`" in _step_40b()


def test_finalize_clean_mode_reaches_the_delegated_child_and_rechecks() -> None:
    content = _cmd(FINALIZE)
    child = _after(content, "**Headless delegated fence (mandatory):**", span=1800)
    assert "Step 4.0b `verify-tip`" in child
    recheck = _after(content, "**Headless re-check before auto-merge:**", span=1600)
    assert "Step 4.0b" in recheck
    assert "`review_tip_check: stale`" in recheck
    sensitive = _after(content, "Because this decision is HEAD-sensitive", span=900)
    assert "Step 4.0 and then Step 4.0b" in sensitive
    assert '"the exact fence"' in sensitive
    assert "  git merge origin/<base> --no-edit\n" in content


# --- contract docs ------------------------------------------------------------


def test_contract_docs_list_both_reasons_and_the_five_fields() -> None:
    contract = _read("docs/headless-contract.md")
    auto_dev = _cmd(AUTO_DEV)
    for text in (contract, auto_dev):
        for reason in NEW_REASONS:
            assert f"| `{reason}` |" in text, reason
        for field in NEW_REVIEW_FIELDS:
            assert field in text, field
    for field in NEW_REVIEW_FIELDS:
        assert f"| `review.{field}` |" in contract, field


def test_headless_contract_has_note_a17() -> None:
    contract = _read("docs/headless-contract.md")
    assert contract.count("**Note (A17, #2787):**") == 1
    note = _after(contract, "**Note (A17, #2787):**", span=2200)
    assert "`null` means not reported" in note
    assert "self-consistency check, not proof of convergence" in note
    assert "open-enum additions" in note
    assert "**No version bump**" in note


def test_config_reference_documents_review_and_the_max_cycles_release() -> None:
    content = _read("config/CONFIG_REFERENCE.md")
    row = content[content.index("| `review` | ReviewConfig |") :].split("\n", 1)[0]
    assert (
        "Raising `review.max_cycles` releases a `max_cycles` stop on a same-tip requeue"
        in row
    )
    assert "`confirm_backend`" in row
    assert "the removed `local` (aider) backend wrote no convergence ledger" in row
    assert "the opencode and `local` REVIEW lanes write no" not in row
    assert "the `local` (aider) REVIEW lane writes no convergence ledger" not in row
    assert "blocked before any agent runs (`unknown executor backend`)" in row
    assert "carry `clean_review_unsupported_backend`" in row
    assert "and to the opencode REVIEW lane (#2806" in row
    assert "ignores it" not in row
    assert "and to the codex REVIEW lane (#2791" in row
    assert "`claude -p`" in row
    assert "`none`" in row
    assert "runs on `client.worker_model` when that is set" in row
    worker_row = content[content.index("| `worker_model` |") :].split("\n", 1)[0]
    assert "codex-lane Claude confirm" in worker_row


def test_config_reference_states_the_codex_lane_default_on_egress() -> None:
    """#2791 G6: the unset default, both opt-outs and the reachable set."""
    content = _read("config/CONFIG_REFERENCE.md")
    row = content[content.index("| `review` | ReviewConfig |") :].split("\n", 1)[0]
    egress = _after(row, "**Default-on egress on codex lanes:**", span=2000)
    assert (
        "with `confirm_backend` unset sends its diff, plan and ticket context "
        "to Claude" in egress
    )
    assert f"The prompt carries the diff, {CONFIRM_PROMPT_PAYLOAD}." in egress
    assert (
        "`confirm_backend: none` or `confirm_backend: codex` is the opt-out" in egress
    )
    assert (
        "The reviewer loads the user's and the checked-out branch's settings, so "
        "their hooks, MCP servers, tools and permission settings apply." in egress
    )
    assert "cw's read-only guard restores attributable worktree writes." in egress
    assert "empty settings sources" not in row
    assert "Read,Grep,Glob" not in row


def test_codex_lane_confirm_prompt_payload_is_stated_identically() -> None:
    """#2791: all three egress statements name the full confirm prompt payload."""
    changelog = changelog_text()
    entry = _after(changelog, "**Codex-lane clean clients now send", span=1600)
    config = _read("config/CONFIG_REFERENCE.md")
    row = config[config.index("| `review` | ReviewConfig |") :].split("\n", 1)[0]
    runbook = _read("docs/dispatch-runbook.md")
    bullet = _after(runbook, "- **Which backend runs.**", span=1800)
    for name, text in (("CHANGELOG", entry), ("CONFIG", row), ("runbook", bullet)):
        assert CONFIRM_PROMPT_PAYLOAD in " ".join(text.split()), name


def test_codex_lane_clean_mode_is_documented() -> None:
    """#2791: the runbook subsection and the headless-contract rows (G2)."""
    runbook = _read("docs/dispatch-runbook.md")
    assert runbook.count("#### Codex-lane clean mode (#2791)") == 1
    section = _codex_lane_section(runbook)
    assert "`review.confirm_backend: none` or `codex`" in section
    assert "`worker_model` (`--model <id>`) when that is set" in section
    assert "skips the codex loop and runs only the Claude confirm" in section
    assert "`codex_convergence_ledger_error`" in section
    assert "`--override-must-fix` is refused" in section
    assert BACKEND_UNAVAILABLE_HEADLINE not in section

    contract = _read("docs/headless-contract.md")
    backend_row = _row(contract, "| `review.confirm_backend` |")
    assert 'an unset `review.confirm_backend` resolves to `"claude"`' in backend_row
    unavailable_row = _row(contract, "| `confirm_backend_unavailable` |")
    assert "`blocker.details` then starts with `backend=claude;`" in unavailable_row

    assert contract.count("| `codex_convergence_ledger_error` |") == 1
    ledger_row = _row(contract, "| `codex_convergence_ledger_error` |")
    assert '`blocker.stage: "stage3_review"`, `retry_eligible: true`' in ledger_row
    assert "BLOCKED_ON_USER" in ledger_row
    assert "dispatch never reads `retry_eligible`" in ledger_row
    assert "nothing auto-retries" in ledger_row
    assert "a failed save is transient" in ledger_row
    assert "repeats identically" in ledger_row
    assert "The park is charged" in ledger_row

    assert contract.count("| `codex_review_worktree_mutated` |") == 1
    mutated_row = _row(contract, "| `codex_review_worktree_mutated` |")
    assert '`blocker.stage: "stage3_review"`, `retry_eligible: false`' in mutated_row
    assert "BLOCKED_ON_USER" in mutated_row
    assert "nothing auto-retries" in mutated_row
    assert "cw dev-queue requeue <T> -c <C> --stage review" in mutated_row
    for token in FORBIDDEN_TOKENS:
        assert token not in ledger_row + mutated_row, token


def _row(text: str, prefix: str) -> str:
    return text[text.index(prefix) :].split("\n", 1)[0]


def _codex_lane_section(runbook: str) -> str:
    """The runbook's codex-lane clean-mode subsection, up to the next heading."""
    start = runbook.index("#### Codex-lane clean mode (#2791)")
    return runbook[start : runbook.index("\n#### ", start + 1)]


def test_confirm_feedback_reentry_is_documented() -> None:
    """#2807: the requeue table, the re-entry bullet, its bound and opt-out."""
    section = _codex_lane_section(_read("docs/dispatch-runbook.md"))
    seeded = _row(section, "| `in_progress` after a dirty Claude confirm at HEAD")
    assert "`review.confirm_reentry` on (the default)" in seeded
    assert "re-runs the codex loop seeded with that confirm round's MUST_FIX" in seeded
    other = _row(section, "| anything else (a stop released, HEAD moved,")
    assert "`review.confirm_reentry: false`" in other
    assert "Claude findings are not fed back" not in section

    bullet = " ".join(_bullet(section, "Claude findings re-enter the loop").split())
    assert "`effective_max_cycles + 1` loop runs" in bullet
    assert "`max_cycles`" in bullet
    assert "oscillation" in bullet
    assert "applies only when a budget is passed" in bullet
    assert "--wall-clock-budget-seconds`" in bullet
    assert "Dispatched lanes pass no budget" in bullet
    assert "still parks with `codex_must_fix_findings`" in bullet
    # #2816: the loop's own cycles are rounds now, so no_progress can fire.
    assert "cannot fire on this lane" not in bullet
    assert "up to 5 fix cycles" not in bullet
    assert "fix cycles dispatched per epoch are bounded by `max_cycles`" in bullet
    assert "`claude_confirm_feedback: round=<n> findings=<k>`" in bullet
    assert "`review.confirm_reentry: false` restores the old behavior" in bullet

    override = " ".join(_bullet(section, "`--override-must-fix` is refused").split())
    # #2834: a dirty Claude confirm round is the one case the override converges.
    assert (
        "outside that confirm-round case an override does not converge the ledger"
        in override
    )
    assert "dirty Claude confirm round at that commit" in override
    assert "saved round verdict covers every overridden finding" in override
    assert "now accepted and converges the ledger" in override
    assert "`cw review converge operator-settle`" in override
    assert "fix memory" in override
    assert "`review.confirm_reentry`" in override


def test_confirm_round_override_is_documented() -> None:
    """#2834: the clean-mode override converges a dirty Claude confirm round."""
    runbook = " ".join(_read("docs/dispatch-runbook.md").split())
    start = runbook.index(
        "**Clean mode: the override converges a dirty Claude confirm round (#2834).**"
    )
    paragraph = runbook[start : runbook.index("**This is not `cw review settle`.**")]
    assert "operator `defer` entry" in paragraph
    assert "`confirm_overrides`" in paragraph
    assert "`max_cycles` included" in paragraph
    assert "`.cw/review-convergence/round-<n>-verdict.json`" in paragraph
    assert "a loop-round park or any other non-converged ledger is still" in paragraph
    assert "same-HEAD REVIEW requeue after an override is a no-op" in paragraph
    assert "carries across a clean merge of the default branch" in paragraph
    assert "`delta-confirm` still applies" in paragraph
    assert "rerun the same command" in paragraph
    events = " ".join(_read("docs/events.md").split())
    assert "`ledger_override: {round, prior_status, prior_stop_reason" in events
    assert "records an attempt, not proof that the ledger converged" in events
    assert '`actor` is `""` there when the operator login is unresolved' in events


def test_per_cycle_loop_rounds_are_documented() -> None:
    """#2816: every dirty codex pass is a ledger round; the guards stay."""
    section = _codex_lane_section(_read("docs/dispatch-runbook.md"))
    bullet = " ".join(
        _bullet(section, "Every codex fix-loop cycle is a ledger round").split()
    )
    assert "(#2816)" in bullet
    assert "every re-review that still has open MUST_FIX findings" in bullet
    for detector in ("no-progress", "oscillation", "`max_cycles`"):
        assert detector in bullet, detector
    assert "`review_not_converging`" in bullet
    assert "`codex_loop_round_stop: decision=<d> round=<n>`" in bullet
    assert "divergence guard and growth budgets remain as additional guards" in bullet
    assert "Blocking mode is unchanged" in bullet

    guards = _read("config/CONFIG_REFERENCE.md")
    window = " ".join(
        _after(guards, "### Codex Fix-Loop Guards (#2633)", span=6000).split()
    )
    assert "anchored at the run's first loop and spans every re-entry (#2816)" in window

    row = _row(guards, "| `review` | ReviewConfig |")
    entry = _after(row, "`confirm_reentry: bool = true` (#2807;", span=1400)
    assert "up to 5 fix cycles" not in entry
    assert "fix cycles dispatched per epoch stay bounded by `max_cycles`" in entry


def test_per_cycle_loop_rounds_changelog_entry() -> None:
    entry = _after(changelog_text(), "**Every codex fix-loop cycle is now a", span=3000)
    entry = " ".join(entry.split("\n- **", 1)[0].split())
    assert "(#2816)" in entry
    assert "`review_not_converging`" in entry
    assert "oscillation" in entry
    assert "earlier" in entry
    assert "Blocking mode is unchanged" in entry


def test_confirm_reentry_key_is_documented_in_config_reference() -> None:
    content = _read("config/CONFIG_REFERENCE.md")
    row = _row(content, "| `review` | ReviewConfig |")
    entry = _after(row, "`confirm_reentry: bool = true` (#2807;", span=900)
    assert "clean mode only, inert in `blocking`" in entry
    assert "codex fix loop is enabled" in entry
    assert "`effective_max_cycles + 1`" in entry
    assert "`false` restores the park on the first Claude MUST_FIX" in entry


def test_confirm_feedback_changelog_entry_names_the_opt_out() -> None:
    entry = _after(
        changelog_text(), "**Claude confirm findings now feed back", span=2000
    )
    entry = entry.split("\n- **", 1)[0]
    assert "(#2807)" in entry
    assert "`review.confirm_reentry`" in entry
    assert "set `false` to keep the park" in entry


_GUARD_ROW = "| `clean_review_unsupported_backend` |"


def test_clean_review_unsupported_backend_is_documented() -> None:
    """#2797: the guard's reason row, the runbook block and the CHANGELOG fix."""
    contract = _read("docs/headless-contract.md")
    assert contract.count(_GUARD_ROW) == 1
    row = _row(contract, _GUARD_ROW)
    assert '`blocker.stage: "stage3_review"`, `retry_eligible: false`' in row
    assert "BLOCKED_ON_USER" in row
    assert "A bare `cw dev-queue requeue` does not clear it" in row
    assert "`local`" in row
    assert "No live producer remains" in row
    assert "until #2806" not in row

    runbook = _read("docs/dispatch-runbook.md")
    assert "still ignores clean mode" not in runbook
    assert "Opencode and `local` REVIEW lanes are blocked instead" not in runbook
    assert "#### Opencode and local REVIEW lanes" not in runbook
    assert "#### Local REVIEW lanes under clean mode" not in runbook
    heading = (
        "#### Parked `stage_unsupported` and "
        "`clean_review_unsupported_backend` rows (#2797)"
    )
    assert runbook.count(heading) == 1
    section = " ".join(_after(runbook, heading, span=1000).split())
    assert "blocked before any agent runs" in section
    assert "`stage_unsupported`" in section
    assert "`clean_review_unsupported_backend`" in section
    assert "A bare `cw dev-queue requeue` re-dispatches into the same block" in section

    changelog = changelog_text()
    entry = _after(changelog, "**Claude-side confirm round for codex-lane", span=4000)
    entry = entry.split("\n- **", 1)[0]
    assert "still ignores clean mode" not in entry
    assert "`clean_review_unsupported_backend`" in entry


def test_config_reference_states_the_opencode_lane_default_on_egress() -> None:
    """#2806: unset confirm egresses to Claude; codex is not an opt-out there."""
    content = _read("config/CONFIG_REFERENCE.md")
    row = content[content.index("| `review` | ReviewConfig |") :].split("\n", 1)[0]
    assert "`claude` for an opencode lane" in row
    egress = _after(row, "**Default-on egress on opencode lanes:**", span=1200)
    assert "`confirm_backend: codex` is not an opt-out" in egress
    assert "`confirm_backend: none` is the only no-egress choice" in egress
    assert "forfeits the independent round" in egress
    assert "begin this egress on their first requeue" in egress
    assert "`confirm_reentry` is inert on opencode lanes" in egress


def test_opencode_lane_clean_mode_is_documented() -> None:
    """#2806: the runbook section names the default, egress and the job."""
    runbook = _read("docs/dispatch-runbook.md")
    heading = "#### Opencode-lane clean mode (#2806)"
    assert runbook.count(heading) == 1
    section = " ".join(_after(runbook, heading, span=6000).split("\n#### ")[0].split())
    for token in (
        "unset `review.confirm_backend` resolves to `claude`",
        "`confirm_backend: codex` is not an opt-out",
        "only `none` avoids egress",
        "forfeits the independent round",
        "begin Claude egress on their first requeue",
        "`cw review converge confirm-job full`",
        "`--job-id`",
        "reviewer has no deadline",
        "`converge status`",
        "`review_not_converging`",
        "`confirm_backend_unavailable`",
        "`agent_block`",
        "`confirm_reentry` is inert",
    ):
        assert token in section, token


def test_hard_boundary_sentence_is_qualified_per_lane_in_both_docs() -> None:
    """#2806: `codex` is an opt-out on a codex lane only; opencode needs `none`.

    The shared reviewer-sandbox text used to say the opt-out was `codex` or
    `none` with no lane qualifier, which would let an opencode operator set
    `codex` expecting no Claude egress. Both docs must carry the qualified
    wording and neither may keep the unqualified sentence.
    """
    unqualified = "The only hard boundary is the"
    qualified = (
        "On a codex lane the only hard boundary is the `review.confirm_backend` opt-out"
    )
    opencode_clause = "on an opencode lane only `none` avoids egress"
    for rel in ("config/CONFIG_REFERENCE.md", "docs/dispatch-runbook.md"):
        text = " ".join(_read(rel).replace("operator's ", "").split())
        assert unqualified not in text, rel
        assert qualified in text, rel
        assert opencode_clause in text, rel


def test_worktree_mutation_park_is_qualified_per_lane_in_both_docs() -> None:
    """#2806: `codex_review_worktree_mutated` is codex-only; opencode is agent_block."""
    unqualified = "parks the ticket (`codex_review_worktree_mutated`)"
    config_qualified = (
        "on a codex lane as `codex_review_worktree_mutated`; on an opencode lane "
        "`cw review confirm` exits 4 (cause `worktree_mutated`) and the agent "
        "parks `agent_block`"
    )
    runbook_qualified = (
        "parks, on a codex lane, as `codex_review_worktree_mutated` instead (on an "
        "opencode lane `cw review confirm` exits 4 with cause `worktree_mutated` "
        "and the agent parks `agent_block`)"
    )
    pinned = {
        "config/CONFIG_REFERENCE.md": config_qualified,
        "docs/dispatch-runbook.md": runbook_qualified,
    }
    for rel, wording in pinned.items():
        text = " ".join(_read(rel).split())
        assert unqualified not in text, rel
        assert wording in text, rel


def test_runbook_states_the_fix_resume_residual_risk() -> None:
    """#2806: `next_action: fix` re-reviews fresh; the unremembered-MUST_FIX risk."""
    runbook = _read("docs/dispatch-runbook.md")
    bullet = " ".join(_bullet(runbook, "Requeue and resume.").split())
    for token in (
        "`fix` is treated as a fresh loop round",
        "Residual risk",
        "a recorded-but-unfixed MUST_FIX is not remembered",
        "`record-round` can record a clean round",
        "under `confirm_backend: none` the ledger then converges on that loop "
        "round alone",
        "`verify-tip` passes at a sha that still carries the bug",
        "worst under `confirm_backend: none`",
        "the independent confirm round is the mitigation",
    ):
        assert token in bullet, token


def test_opencode_lane_changelog_entry() -> None:
    changelog = changelog_text()
    assert "(#2806)" in changelog
    added = _after(changelog, "**Opencode REVIEW lanes now run", span=2400)
    assert "`cw review converge record-round --defer-should-fix`" in added
    assert "byte-identical" in added
    changed = _after(changelog, "**Opencode-lane clean clients now send", span=1600)
    changed = changed.split("\n- **", 1)[0]
    assert "`confirm_backend: codex` is not an opt-out" in changed
    assert "only `confirm_backend: none` avoids egress" in changed
    assert "begin this egress on their first requeue" in changed
    assert "forfeits the independent round" in changed


# --- interactive refusal (R24) ------------------------------------------------


@pytest.mark.parametrize("name", [AUTO_DEV, REVIEW])
def test_interactive_refusal_reads_dispatch_refusal_with_a_headless_branch(
    name: str,
) -> None:
    content = _cmd(name)
    assert "`dispatch_refusal`" in content
    assert "no fallback to `blocking`" in content or "never falls back" in content
    for token in BLOCKED_TOKENS:
        assert token in content, token
    assert "retry_eligible: false" in content
    assert "never print and stop" in content
    assert "not reachable in practice" not in content


def test_auto_dev_step_zero_sits_before_intake() -> None:
    content = _cmd(AUTO_DEV)
    flow = content[content.index("## Chained Pipeline Flow") :]
    assert flow.index("0. **Clean-mode dispatch check") < flow.index("1. **Intake**")
    assert "`done` event" in flow[: flow.index("1. **Intake**")]


def test_no_doc_names_the_withdrawn_tokens() -> None:
    for rel in DOC_FILES:
        text = _read(rel)
        for token in FORBIDDEN_TOKENS:
            assert token not in text, f"{rel}: {token}"


def test_core_never_has_a_bare_print_and_stop_without_a_headless_branch() -> None:
    for name in (AUTO_DEV, REVIEW):
        content = _cmd(name)
        for match in re.finditer(r"print `dispatch_refusal` and stop", content):
            window = content[match.start() : match.start() + 1200]
            assert "Headless" in window, name


# --- skills and runbook -------------------------------------------------------


def test_orchestration_skill_and_runbook_carry_the_dispatch_guidance() -> None:
    skill = _read(".claude/skills/cw-orchestration/SKILL.md")
    runbook = _read("docs/dispatch-runbook.md")
    for text in (skill, runbook):
        assert "refuses" in text
        assert "`cw dev-queue add <T> -c <C> --lane <lane>`" in text or (
            "cw dev-queue add <T> -c <C>" in text
        )
        assert "cw dev-queue" in text


def test_skills_and_runbook_give_each_stop_its_release_command() -> None:
    for rel in (
        ".claude/skills/cw-orchestration/SKILL.md",
        "docs/dispatch-runbook.md",
    ):
        text = _read(rel)
        assert "cw review converge operator-settle" in text, rel
        assert "`review_not_converging`" in text, rel
        assert "no_progress" in text, rel
    runbook = _read("docs/dispatch-runbook.md")
    for stop in STOPS:
        assert f"| `{stop}` |" in runbook, stop
    row = runbook[runbook.index("| `no_progress` |") :].split("\n", 1)[0]
    assert "terminal, no other release" in row
    skill = _read(".claude/skills/cw-orchestration/SKILL.md")
    assert "A `no_progress` stop is terminal until a commit lands" in skill
    sprint = _read(".claude/skills/orchestrate-sprint/SKILL.md")
    for reason in (*NEW_REASONS, "review_blocked", "review_operator_actionable"):
        assert f"`{reason}`" in sprint, reason


def test_runbook_carries_the_single_uncharged_sentence() -> None:
    runbook = _read("docs/dispatch-runbook.md")
    assert runbook.count(BACKEND_UNAVAILABLE_HEADLINE) == 1


def test_queue_peek_skill_states_no_age_rule_or_session_timeout() -> None:
    """#4636: peek has no age verdict and cw enforces no session timeout."""
    skill = _read(".claude/skills/cw-queue-peek/SKILL.md")
    for gone in ("60-min", "age_min", "age rules", "queue_peek_convergence"):
        assert gone not in skill, gone
    assert "waiting on" in skill


def test_queue_peek_mismatch_wedge_test_does_not_depend_on_a_wait() -> None:
    """#4636: an observed wait softens the idle-stall rules only."""
    skill = _read(".claude/skills/cw-queue-peek/SKILL.md")
    start = skill.index("## Row/session mismatch: wait vs. wedge")
    section = skill[start : skill.index("## Acting on recommendations", start)]
    flat = " ".join(section.split())
    assert (
        "Only read the mismatch as a true wedge when `idle_m` crosses the ladder's "
        "existing stall thresholds (rules 6/7 above) OR the session is absent from "
        "the roster altogether — the same evidence the ladder's rule 10 liveness "
        "gate already requires before any STOP."
    ) in flat
    for gone in ("names no wait", "waiting on", "rule 9", "Rules 9"):
        assert gone not in flat, gone


def test_events_doc_names_operator_settle_as_a_second_settled_emitter() -> None:
    events = _read("docs/events.md")
    window = _after(events, "### `review.finding_settled`", span=900)
    assert "cw review converge operator-settle" in window
    assert "`N/A`" in window
    assert "not a new event type" in window


def test_events_doc_names_the_operator_defer_outcome_and_engine_key() -> None:
    """#3039: ``--outcome defer`` emits ``DEFERRED`` keyed ``engine::<fingerprint>``."""
    events = _read("docs/events.md")
    window = _after(events, "### `review.finding_settled`", span=1200)
    assert "--outcome defer" in window
    assert '"DEFERRED"' in window
    assert "`engine::<fingerprint>`" in window


# --- stale reason lists (R17) -------------------------------------------------


@pytest.mark.parametrize(
    ("rel", "anchor"),
    [
        ("src/cw/data/GUIDE.md", "`dependency_unmerged`"),
        ("docs/events.md", '`"awaiting_operator_availability"`'),
        ("docs/dispatch-runbook.md", "`dependency_unmerged`"),
        ("config/CONFIG_REFERENCE.md", "# dependency_unmerged"),
        ("src/cw/dev_queue/dispositions.py", '"dependency_unmerged"'),
    ],
)
def test_operator_unavailable_reason_lists_name_confirm_backend_unavailable(
    rel: str, anchor: str
) -> None:
    window = _after(_read(rel), anchor, span=300)
    assert "confirm_backend_unavailable" in window


# --- clean-mode invariants ----------------------------------------------------


def test_sparse_skip_token_is_never_appended_in_clean_mode() -> None:
    content = _cmd(REVIEW)
    window = _after(
        content,
        "**Clean mode: the sparse-feedback skip never fires.**",
        span=900,
    )
    assert "`rereview_skipped_sparse` is never appended in clean mode" in window


# --- review configuration is read from the default branch (#3038) -------------

_CONFIG_REVIEW_MD = ".claude/commands/review.md"
_CONFIG_AUTO_DEV_REVIEW_MD = ".claude/commands/auto-dev-review.md"
_CANONICAL_DEFAULT_BRANCH_SENTENCE = (
    "`<default-branch>` is the repository default branch: the name that "
    "`git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading "
    "`origin/` removed, or `main` when that command fails."
)
_MODIFIED_DETECTION_COMMAND = (
    '`git diff --name-only --no-renames "$(git merge-base "$REVIEW_CONFIG_REF" '
    'HEAD)" HEAD -- .claude/review-extras.md .claude/review-policy.md '
    ".claude/sensitive-files.yml .github/sensitive-files.yml`"
)
_INSTRUCTION_ONLY_CLAUSE = "This prose is instruction-only and derives the name itself"
_OPENCODE_CLAIMS = (
    "the opencode lane is instruction-only",
    "self-reported by the agent",
    "can read a different ref than the codex lane",
)
_ENFORCEMENT_CLAIMS = ("cw enforces", "is enforced by cw")


def _changelog_3038_bullet() -> str:
    return changelog_entry("(#3038, RFC 0017 I2)")


def _runbook_3038_subsection() -> str:
    content = _read("docs/dispatch-runbook.md")
    heading = "### Review configuration is read from the default branch (#3038)"
    start = content.index(heading)
    end = content.index("\n### ", start + len(heading))
    return content[start:end]


@pytest.mark.parametrize(
    ("rel", "files"),
    [
        # The registry lookup reads both manifests through the generic
        # `<path>` form; extras and policy are named individually.
        (
            _CONFIG_REVIEW_MD,
            (
                "<path>",
                ".claude/review-extras.md",
                ".claude/review-policy.md",
            ),
        ),
        (
            _CONFIG_AUTO_DEV_REVIEW_MD,
            (".claude/review-extras.md", ".claude/sensitive-files.yml"),
        ),
    ],
)
def test_review_config_prose_reads_from_the_default_branch(
    rel: str, files: tuple[str, ...]
) -> None:
    content = _read(rel)
    for path in files:
        assert f'git show "$REVIEW_CONFIG_REF:{path}"' in content, path
    assert _MODIFIED_DETECTION_COMMAND in content
    assert _CANONICAL_DEFAULT_BRANCH_SENTENCE in content
    assert _INSTRUCTION_ONLY_CLAUSE in content
    assert "never read the working-tree copy" in content


def test_review_md_no_longer_names_the_repo_root_copies() -> None:
    content = _read(_CONFIG_REVIEW_MD)
    assert "at the repo root" not in content
    assert "at the project root" not in content


def test_review_md_reports_the_config_lines_at_both_sites() -> None:
    content = _read(_CONFIG_REVIEW_MD)
    assert content.count("**Review configuration modified by branch:**") == 2
    assert content.count("**Review configuration unavailable:**") == 2
    assert content.count("**Review configuration read from:**") == 2


def test_auto_dev_review_md_records_the_friction_entry() -> None:
    content = _read(_CONFIG_AUTO_DEV_REVIEW_MD)
    assert "review_config_modified: <paths>" in content
    assert (
        "(for example `review_config_modified: .claude/review-extras.md, "
        ".claude/sensitive-files.yml`)"
    ) in content
    assert "review_config_unavailable: <default-branch>" in content


@pytest.mark.parametrize(
    "text",
    [_changelog_3038_bullet, _runbook_3038_subsection],
    ids=["changelog", "runbook"],
)
def test_opencode_lane_is_described_as_instruction_only(
    text: Callable[[], str],
) -> None:
    body = text()
    for claim in _OPENCODE_CLAIMS:
        assert claim in body, claim
    for claim in _ENFORCEMENT_CLAIMS:
        assert claim not in body, claim


def test_runbook_quotes_the_verdict_notes() -> None:
    body = _runbook_3038_subsection()
    assert "**REVIEW CONFIGURATION UNAVAILABLE** — neither " in body
    assert "**REVIEW CONFIGURATION MODIFIED BY BRANCH** — this branch changed " in body
    assert "_Review configuration read from `origin/main`" in body


def test_sensitive_files_manifest_says_it_is_read_from_the_default_branch() -> None:
    text = _read(".claude/sensitive-files.yml")
    assert "READ FROM THE DEFAULT BRANCH (#3038, RFC 0017 I2)" in text
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    assert isinstance(data["sensitive_files"], list)
    assert data["sensitive_files"]
