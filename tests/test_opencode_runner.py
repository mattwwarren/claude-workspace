"""Tests for cw.opencode_runner — OpencodeRunner + JSONL sentinel harvest (#1669)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from cw.auto_dev_result import (
    BLOCKER_REASON_NO_RESULT_EMITTED,
    BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED,
    BLOCKER_REASON_STATUS_UNKNOWN,
    BLOCKER_REASON_VALIDATION_FAILED,
    AutoDevResult,
    BlockedResult,
    StageReached,
    parse_stdout,
)
from cw.bindings_block import REVIEW_NO_TRACKER_LINE, render_bindings_block
from cw.contract_manifest._render import CLAUDE_ONLY_DENYLIST
from cw.executor_diagnostics import diagnostics_bundle_dir, render_bundle_path
from cw.models import Stage
from cw.models.bindings import Bindings, Harness
from cw.models.gate_job_rule import GATE_JOB_RULE
from cw.models.review_severity_bar import REVIEW_SEVERITY_BAR
from cw.opencode_clean_review import REVIEW_CONFIG_INSTRUCTION
from cw.opencode_runner import (
    OPENCODE_LOG_RELATIVE_PATH,
    OPENCODE_NO_OUTPUT,
    OPENCODE_NOT_FOUND,
    STAGE4A_MERGE_GATE,
    SUPPORTED_STAGES,
    RealOpencodeRunner,
    _supports_v1_flags,
    build_argv,
    build_env,
    build_stage_prompt,
    extract_text_from_jsonl,
    make_blocked,
    opencode_available,
    parse_last_sentinel,
    resolve_finalize_command_file,
    stage_entry_marker,
    synthesize_opencode_result,
)
from cw.stage_preamble import (
    COMMENT_PROVENANCE_RULE,
    GIT_STASH_RULE,
    HOST_KILL_RULE,
    INBOX_CHECK_RULE,
    PROCESS_WAIT_RULE,
    _stage_preamble,
)
from cw.worktree import resolve_worker_tmpdir
from tests._opencode_helpers import (
    earlier_stage_then_final_log,
    framed,
    invalid_merge_gate_frame,
    log_content,
    text_event,
    write_opencode_log,
)
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._tool_fakes import path_with_stub

if TYPE_CHECKING:
    from tests._opencode_helpers import LogLine


def _make_task(ticket_id: str = "T-1", stage: Stage = Stage.FINALIZE) -> MagicMock:
    task = MagicMock()
    task.ticket_id = ticket_id
    task.scope_hint = None
    task.stage = stage
    return task


# ---------------------------------------------------------------------------
# opencode_available
# ---------------------------------------------------------------------------


def test_opencode_available_returns_bool() -> None:
    """opencode_available() returns a bool (True or False depending on PATH)."""
    with patch("cw.opencode_runner.shutil.which", return_value="/usr/bin/opencode"):
        assert opencode_available() is True
    with patch("cw.opencode_runner.shutil.which", return_value=None):
        assert opencode_available() is False


# ---------------------------------------------------------------------------
# build_argv
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", [None, "genhealth/glm-5.2"])
@pytest.mark.parametrize("v1_flags", [True, False])
def test_build_argv_is_exact(tmp_path: Path, model: str | None, v1_flags: bool) -> None:
    """Only 1.x gets ``--dir``; no version gets ``--pure`` (#2654, #4595)."""
    argv = build_argv(model, tmp_path, "do the thing", v1_flags=v1_flags)
    assert argv == [
        "opencode",
        "run",
        "--format",
        "json",
        *(["--dir", str(tmp_path)] if v1_flags else []),
        *(["--model", model] if model is not None else []),
        "do the thing",
    ]
    assert "--pure" not in argv


@pytest.mark.parametrize(
    ("help_text", "expected"),
    [
        ("--format --pure --auto --dir", True),
        ("--standalone --format --auto --model", False),
    ],
)
def test_supports_v1_flags_probe(help_text: str, expected: bool) -> None:
    """The help probe detects flags from stdout/stderr and is cached."""
    _supports_v1_flags.cache_clear()
    done = subprocess.CompletedProcess([], 0, stdout="", stderr=help_text)
    with patch("cw.opencode_runner.subprocess.run", return_value=done):
        assert _supports_v1_flags() is expected
    _supports_v1_flags.cache_clear()


def test_supports_v1_flags_probe_failure_assumes_v2() -> None:
    """Missing binary / timeout falls back to the v2 (flag-free) argv."""
    _supports_v1_flags.cache_clear()
    with patch("cw.opencode_runner.subprocess.run", side_effect=OSError):
        assert _supports_v1_flags() is False
    _supports_v1_flags.cache_clear()


@pytest.mark.parametrize("supported", [True, False])
def test_build_argv_default_probes(tmp_path: Path, supported: bool) -> None:
    """v1_flags=None defers to the probe."""
    with patch("cw.opencode_runner._supports_v1_flags", return_value=supported):
        assert ("--dir" in build_argv(None, tmp_path, "p")) is supported


def test_build_argv_default_probe_ignores_a_host_opencode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unpatched probe cannot see an opencode 1.x installed on the host (#2664).

    A stub that advertises ``--pure``/``--dir`` sits first on ``PATH``, so
    without the ``Popen``-layer launch guard the real probe would answer
    ``True`` here -- exactly what a developer machine with ``/usr/bin/opencode``
    1.x did to ``test_opencode_executor_spawn_runner_path``. CI has no such
    binary, so the probe fails and the flag-free argv is the one under test.
    The stub lives outside the test root, where a host install would: a stub
    under ``tmp_path`` is a test's own fake and would be allowed to run.
    """
    with tempfile.TemporaryDirectory(prefix="cw-host-bin-") as host:
        path_with_stub(
            monkeypatch, Path(host), "opencode", '#!/bin/sh\necho "--pure --dir"\n'
        )
        _supports_v1_flags.cache_clear()

        assert "--dir" not in build_argv(None, tmp_path, "p")
        assert _supports_v1_flags() is False

    _supports_v1_flags.cache_clear()


# ---------------------------------------------------------------------------
# build_env
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "optional",
    [
        {},
        {
            "OPENCODE_CONFIG": "/cfg/custom.json",
            "XDG_CONFIG_HOME": "/cfg",
            "SLACK_MCP_CLIENT_ID": "dummy-id",
            "AWS_SECRET_KEY": "dummy-value",
        },
    ],
    ids=["optional-absent", "optional-present"],
)
def test_build_env_is_the_parent_environment_plus_scratch_dirs(
    tmp_path: Path, optional: dict[str, str]
) -> None:
    """#4595: nothing is dropped and nothing else is added."""
    base = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"]}
    scratch = str(resolve_worker_tmpdir(tmp_path))
    with patch.dict("os.environ", {**base, **optional}, clear=True):
        env = build_env(tmp_path)
        parent = dict(os.environ)
    assert parent == {**base, **optional}
    assert env == {**parent, "TMPDIR": scratch, "TMP": scratch, "TEMP": scratch}


def test_build_env_delegates_tmpdir_to_shared_helper(tmp_path: Path) -> None:
    """An ambient TMPDIR is overridden by the per-worktree one (#2470).

    The parent environment is passed whole, so without the override the
    orchestrator's own TMPDIR would reach the worker.
    """
    with patch.dict("os.environ", {"TMPDIR": "/var/folders/xx/T/"}, clear=False):
        env = build_env(tmp_path)
    assert env["TMPDIR"] == str(resolve_worker_tmpdir(tmp_path))


# ---------------------------------------------------------------------------
# make_blocked
# ---------------------------------------------------------------------------


def test_make_blocked_returns_valid_auto_dev_result(tmp_path: Path) -> None:
    """make_blocked returns a schema-valid AutoDevResult with the given reason."""
    result = make_blocked(
        ticket_id="T-1",
        worktree=tmp_path,
        reason=OPENCODE_NOT_FOUND,
    )
    assert isinstance(result, AutoDevResult)
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == OPENCODE_NOT_FOUND
    assert "user_resolve_opencode_executor_failure" in result.next_actions


# ---------------------------------------------------------------------------
# extract_text_from_jsonl
# ---------------------------------------------------------------------------


def test_extract_text_from_jsonl_returns_text_content() -> None:
    """extract_text_from_jsonl concatenates text event payloads."""
    events = [
        json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
        json.dumps({"type": "text", "part": {"text": "hello "}}),
        json.dumps({"type": "step_finish", "part": {"reason": "stop"}}),
        json.dumps({"type": "text", "part": {"text": "world"}}),
    ]
    log_content = "\n".join(events)
    assert extract_text_from_jsonl(log_content) == "hello world"


def test_extract_text_from_jsonl_empty_content() -> None:
    """extract_text_from_jsonl returns empty string for no text events."""
    events = [
        json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
        json.dumps({"type": "step_finish", "part": {"reason": "stop"}}),
    ]
    assert extract_text_from_jsonl("\n".join(events)) == ""


def test_extract_text_from_jsonl_malformed_lines() -> None:
    """extract_text_from_jsonl skips unparseable lines."""
    log_content = "\n".join(
        [
            "not json",
            json.dumps({"type": "text", "part": {"text": "ok"}}),
            "",
            "{broken",
        ]
    )
    assert extract_text_from_jsonl(log_content) == "ok"


def test_extract_text_from_jsonl_empty_string() -> None:
    """extract_text_from_jsonl returns empty string for empty input."""
    assert extract_text_from_jsonl("") == ""


# ---------------------------------------------------------------------------
# RealOpencodeRunner
# ---------------------------------------------------------------------------


def test_real_runner_creates_log_file(tmp_path: Path) -> None:
    """RealOpencodeRunner.launch() creates .cw/opencode.log and redirects stdout."""
    runner = RealOpencodeRunner()
    argv = ["echo", "test-output"]
    env = {"HOME": "/tmp", "PATH": "/usr/bin:/bin"}

    proc = runner.launch(tmp_path, argv, env)
    proc.wait()
    log_path = tmp_path / OPENCODE_LOG_RELATIVE_PATH
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "test-output" in content


def test_real_runner_launch_passes_start_new_session(tmp_path: Path) -> None:
    """RealOpencodeRunner.launch() passes start_new_session=True to Popen."""
    runner = RealOpencodeRunner()
    with patch("cw.executor_launch.subprocess.Popen") as mock_popen:
        runner.launch(tmp_path, ["echo", "test-output"], {})
    assert mock_popen.call_args.kwargs["start_new_session"] is True


def test_real_runner_launch_child_gets_own_process_group(tmp_path: Path) -> None:
    """The real child's pgid differs from the test process's own pgid."""
    runner = RealOpencodeRunner()
    proc = runner.launch(tmp_path, ["sleep", "60"], {"PATH": os.environ["PATH"]})
    try:
        assert os.getpgid(proc.pid) != os.getpgid(0)
    finally:
        proc.kill()
        proc.wait()


# ---------------------------------------------------------------------------
# synthesize_opencode_result
# ---------------------------------------------------------------------------


def test_synthesize_opencode_result_sentinel_found(
    tmp_path: Path,
) -> None:
    """Sentinel in log → parsed AutoDevResult returned."""
    blocked = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="test-reason")
    sentinel_json = blocked.model_dump_json()
    sentinel_text = f"<<<AUTO_DEV_RESULT\n{sentinel_json}\nAUTO_DEV_RESULT>>>"
    text_event = json.dumps({"type": "text", "part": {"text": sentinel_text}})
    log_path = tmp_path / OPENCODE_LOG_RELATIVE_PATH
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(text_event, encoding="utf-8")

    result = synthesize_opencode_result(
        task=_make_task(),
        worktree=tmp_path,
        session_id="test-sid",
    )
    assert isinstance(result, AutoDevResult)
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "test-reason"


def test_synthesize_opencode_result_no_sentinel(
    tmp_path: Path,
) -> None:
    """No sentinel in log → OPENCODE_NO_OUTPUT blocked result."""
    log_content = json.dumps({"type": "text", "part": {"text": "no sentinel here"}})
    log_path = tmp_path / OPENCODE_LOG_RELATIVE_PATH
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(log_content, encoding="utf-8")

    result = synthesize_opencode_result(
        task=_make_task(),
        worktree=tmp_path,
        session_id="test-sid",
    )
    assert isinstance(result, AutoDevResult)
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == OPENCODE_NO_OUTPUT
    assert result.blocker.retry_eligible is True


def test_synthesize_opencode_result_missing_log(
    tmp_path: Path,
) -> None:
    """synthesize_opencode_result returns OPENCODE_NO_OUTPUT when log is missing."""
    result = synthesize_opencode_result(
        task=_make_task(),
        worktree=tmp_path,
        session_id=None,
    )
    assert isinstance(result, AutoDevResult)
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == OPENCODE_NO_OUTPUT


def test_synthesize_opencode_result_empty_log(
    tmp_path: Path,
) -> None:
    """synthesize_opencode_result returns OPENCODE_NO_OUTPUT when log is empty."""
    log_path = tmp_path / OPENCODE_LOG_RELATIVE_PATH
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("", encoding="utf-8")

    result = synthesize_opencode_result(
        task=_make_task(),
        worktree=tmp_path,
        session_id=None,
    )
    assert isinstance(result, AutoDevResult)
    assert result.blocker is not None
    assert result.blocker.reason == OPENCODE_NO_OUTPUT


@pytest.mark.parametrize(
    ("stage", "expected_marker"),
    [
        (Stage.PLAN, "stage1_plan"),
        (Stage.IMPL, "stage2_impl"),
        (Stage.REVIEW, "stage3_review"),
        (Stage.FINALIZE, "stage4a_merge_gate"),
    ],
)
def test_synthesize_opencode_result_no_output_carries_task_stage(
    tmp_path: Path,
    stage: Stage,
    expected_marker: str,
) -> None:
    """A no-output failure reports the dispatched stage's own entry marker.

    A stage2_impl default on a PLAN-stage failure classifies as a later-stage
    self-escalation and dispatch walks task.stage forward past planning
    (_resolve_stage_walk) — the failure marker must be the stage the task
    was AT.
    """
    result = synthesize_opencode_result(
        task=_make_task(stage=stage),
        worktree=tmp_path,
        session_id=None,
    )
    assert result.blocker is not None
    assert result.blocker.reason == OPENCODE_NO_OUTPUT
    assert result.stage_reached == expected_marker
    assert result.blocker.stage == expected_marker


# ---------------------------------------------------------------------------
# Last-sentinel selection (#2490)
#
# Fixture provenance (composed arrangement, HYPOTHESIZED robustness lines, no
# capture of the failing session): see tests/_opencode_helpers.py.
# ---------------------------------------------------------------------------


def _finalize_blocked(
    worktree: Path,
    *,
    reason: str,
    stage: StageReached = "stage4a_merge_gate",
    ticket_id: str = "T-1",
) -> AutoDevResult:
    """A finalize-stage ``blocked`` sentinel shaped like the #2490 variant.

    Mirrors the ticket's second report: ``blocker.stage: stage4a_merge_gate``,
    ``reason: prior_pipeline_pr_open``, a ``recovery_hint`` and
    ``retry_eligible: true``.
    """
    base = make_blocked(
        ticket_id=ticket_id,
        worktree=worktree,
        reason=reason,
        details="blocked by PR #2468 which is still open",
        retry_eligible=True,
        stage_reached=stage,
    )
    assert base.blocker is not None
    blocker = base.blocker.model_copy(
        update={"recovery_hint": "merge PR #2468 then requeue"}
    )
    return base.model_copy(update={"blocker": blocker})


def _stage_walk_log(worktree: Path) -> list[LogLine]:
    """A finalize session log: an earlier stage's sentinel quoted, then the final."""
    earlier = make_blocked(
        ticket_id="T-1", worktree=worktree, reason="impl_failed"
    )  # stage2_impl
    final = _finalize_blocked(worktree, reason="prior_pipeline_pr_open")
    return earlier_stage_then_final_log(earlier, final)


def _events_log(*texts: str) -> str:
    """JSONL log with one ``text`` event per *texts* entry."""
    return log_content([text_event(t) for t in texts])


def _assert_reason(result: AutoDevResult | BlockedResult | None, reason: str) -> None:
    """*result* is a block whose ``blocker.reason`` is *reason*."""
    assert result is not None
    assert result.blocker is not None
    assert result.blocker.reason == reason


def test_parse_last_sentinel_takes_final_block_over_earlier_stage(
    tmp_path: Path,
) -> None:
    """An earlier stage's quoted sentinel neither shadows nor poisons the last."""
    log = log_content(_stage_walk_log(tmp_path))

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    assert result.stage_reached == "stage4a_merge_gate"
    assert result.blocker is not None
    assert result.blocker.reason == "prior_pipeline_pr_open"


def test_synthesize_opencode_result_keeps_final_blocked_sentinel_after_earlier_one(
    tmp_path: Path,
) -> None:
    """#2490: the final finalize ``blocked`` result survives an earlier sentinel.

    Before the fix the two blocks were concatenated and read as
    ``multiple_result_blocks``, so the real result became ``opencode_no_output``
    and its ``prior_pipeline_pr_open`` reason / ``recovery_hint`` were lost.
    """
    write_opencode_log(tmp_path, _stage_walk_log(tmp_path))

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    assert result.status == "blocked"
    assert result.stage_reached == "stage4a_merge_gate"
    assert result.blocker is not None
    assert result.blocker.reason == "prior_pipeline_pr_open"
    assert result.blocker.recovery_hint == "merge PR #2468 then requeue"
    assert result.blocker.retry_eligible is True


def test_parse_last_sentinel_last_block_wins_within_one_event(
    tmp_path: Path,
) -> None:
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    final = _finalize_blocked(tmp_path, reason="merge_conflict_post_push")
    log = _events_log(f"{framed(earlier)}\n\n{framed(final)}")

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "merge_conflict_post_push")


_TEMPLATE_BLOCK = (
    '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "ticket_id": "<ticket-id>", '
    '"status": "<stage_complete | blocked>"}\nAUTO_DEV_RESULT>>>'
)


def test_parse_last_sentinel_skips_placeholder_template_block(
    tmp_path: Path,
) -> None:
    """The command file's worked example (``<ticket-id>``) is never a result."""
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    log = _events_log(_TEMPLATE_BLOCK, framed(final), _TEMPLATE_BLOCK)

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_real_block_after_a_placeholder_event(
    tmp_path: Path,
) -> None:
    """A real result in an event AFTER a placeholder event is still returned."""
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    log = _events_log(_TEMPLATE_BLOCK, framed(final))

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_real_status_with_angle_ticket_id_is_not_a_placeholder(
    tmp_path: Path,
) -> None:
    """The placeholder gate needs BOTH fields templated: a real status survives."""
    odd = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open", ticket_id="<x>")
    log = _events_log(framed(odd))

    result = parse_last_sentinel(log, ticket_id="<x>")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "<x>"


def test_parse_last_sentinel_unusable_last_block_is_not_replaced_by_earlier(
    tmp_path: Path,
) -> None:
    """A malformed final block must not resurrect the earlier stage's result."""
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    broken = "<<<AUTO_DEV_RESULT\n{not json\nAUTO_DEV_RESULT>>>"

    result = parse_last_sentinel(_events_log(framed(earlier), broken), ticket_id="T-1")

    assert isinstance(result, BlockedResult)
    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)


def test_synthesize_malformed_last_block_propagates_no_result_emitted(
    tmp_path: Path,
) -> None:
    """The parser's ``no_result_emitted`` reason reaches the harvest (#2629)."""
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    broken = "<<<AUTO_DEV_RESULT\n{not json\nAUTO_DEV_RESULT>>>"
    write_opencode_log(tmp_path, [text_event(framed(earlier)), text_event(broken)])

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)
    assert result.blocker is not None
    assert "JSON parse failed" in result.blocker.details
    assert result.blocker.retry_eligible is True
    assert result.blocker.stage == "stage4a_merge_gate"


def _validation_failed_events(worktree: Path) -> list[LogLine]:
    """A log whose final block is a ``merge_gate_blocked`` frame with ``pr`` set."""
    earlier = make_blocked(ticket_id="T-1", worktree=worktree, reason="impl_failed")
    return [
        text_event(framed(earlier)),
        text_event(invalid_merge_gate_frame(worktree)),
        {"type": "step_finish", "part": {"reason": "stop"}},
    ]


def test_synthesize_validation_failed_sentinel_propagates_reason_and_details(
    tmp_path: Path,
) -> None:
    """The ticket's case: ``validation_failed`` replaces ``opencode_no_output``."""
    write_opencode_log(tmp_path, _validation_failed_events(tmp_path))

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, BLOCKER_REASON_VALIDATION_FAILED)
    assert result.status == "blocked"
    assert result.blocker is not None
    assert "pr must be null" in result.blocker.details
    assert "merge_gate_blocked" in result.blocker.details
    assert result.blocker.retry_eligible is True
    assert result.blocker.retry_delay_seconds == 0
    assert result.stage_reached == "stage4a_merge_gate"
    assert result.blocker.stage == "stage4a_merge_gate"


@pytest.mark.parametrize(
    ("stage", "expected_marker"),
    [
        (Stage.PLAN, "stage1_plan"),
        (Stage.IMPL, "stage2_impl"),
        (Stage.REVIEW, "stage3_review"),
        (Stage.FINALIZE, "stage4a_merge_gate"),
    ],
)
def test_synthesize_propagated_blocker_carries_task_stage(
    tmp_path: Path,
    stage: Stage,
    expected_marker: str,
) -> None:
    """A propagated blocker is pinned to the dispatched stage, not ``unknown``."""
    write_opencode_log(tmp_path, _validation_failed_events(tmp_path))

    result = synthesize_opencode_result(
        task=_make_task(stage=stage), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, BLOCKER_REASON_VALIDATION_FAILED)
    assert result.blocker is not None
    assert result.blocker.stage != "unknown"
    assert result.stage_reached == expected_marker
    assert result.blocker.stage == expected_marker
    if stage is Stage.PLAN:
        assert result.scope.lines_actual is None


def test_synthesize_truncated_final_frame_propagates_no_result_emitted(
    tmp_path: Path,
) -> None:
    """An unclosed final frame surfaces as ``no_result_emitted``."""
    truncated = '<<<AUTO_DEV_RESULT\n{"schema_version": 8'
    write_opencode_log(tmp_path, [text_event(truncated)])

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)
    assert result.blocker is not None
    assert result.blocker.details.startswith(
        "worker emitted an unusable AUTO_DEV_RESULT sentinel: "
    )
    assert "opening sentinel present, close missing" in result.blocker.details


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"status": "bogus"}, BLOCKER_REASON_STATUS_UNKNOWN),
        ({"schema_version": 99}, BLOCKER_REASON_SCHEMA_VERSION_UNSUPPORTED),
    ],
)
def test_synthesize_unsupported_parse_failure_reasons_propagate(
    tmp_path: Path,
    override: dict[str, object],
    reason: str,
) -> None:
    """``status_unknown`` and ``schema_version_unsupported`` propagate too."""
    payload = make_blocked(
        ticket_id="T-1", worktree=tmp_path, reason="agent_block"
    ).model_dump(mode="json")
    payload.update(override)
    frame = f"<<<AUTO_DEV_RESULT\n{json.dumps(payload)}\nAUTO_DEV_RESULT>>>"
    write_opencode_log(tmp_path, [text_event(frame)])

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, reason)


def test_synthesize_propagated_blocker_persists_diagnostics_with_session_id(
    tmp_path: Path,
) -> None:
    """With a session id, the propagated path writes a bundle and a pointer (#2629)."""
    write_opencode_log(tmp_path, _validation_failed_events(tmp_path))

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id="s-2629"
    )

    _assert_reason(result, BLOCKER_REASON_VALIDATION_FAILED)
    assert result.blocker is not None
    pointer = f"[diagnostics: {render_bundle_path('s-2629')}]"
    assert result.blocker.details.endswith(pointer)
    bundles = list(
        diagnostics_bundle_dir("s-2629").glob("opencode-schema_mismatch-*.json")
    )
    assert len(bundles) == 1
    bundle = json.loads(bundles[0].read_text(encoding="utf-8"))
    assert "merge_gate_blocked" in bundle["stdout_excerpt"]


def test_synthesize_no_result_emitted_persists_missing_output_bundle(
    tmp_path: Path,
) -> None:
    """``no_result_emitted`` takes the ``missing_output`` category."""
    broken = "<<<AUTO_DEV_RESULT\n{not json\nAUTO_DEV_RESULT>>>"
    write_opencode_log(tmp_path, [text_event(broken)])

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id="s-missing"
    )

    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)
    bundles = list(
        diagnostics_bundle_dir("s-missing").glob("opencode-missing_output-*.json")
    )
    assert len(bundles) == 1


def test_synthesize_propagated_blocker_without_session_id_has_no_pointer(
    tmp_path: Path,
) -> None:
    """No session id means no bundle and no ``[diagnostics:`` pointer."""
    write_opencode_log(tmp_path, _validation_failed_events(tmp_path))

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, BLOCKER_REASON_VALIDATION_FAILED)
    assert result.blocker is not None
    assert "[diagnostics:" not in result.blocker.details


def test_synthesize_propagated_details_are_bounded(tmp_path: Path) -> None:
    """A huge malformed payload is head-truncated, and the pointer is still appended."""
    payload = "{" + "x" * 20_000
    broken = f"<<<AUTO_DEV_RESULT\n{payload}\nAUTO_DEV_RESULT>>>"
    write_opencode_log(tmp_path, [text_event(broken)])

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id="s-bounded"
    )

    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)
    assert result.blocker is not None
    details = result.blocker.details
    pointer = f"[diagnostics: {render_bundle_path('s-bounded')}]"
    assert len(details) <= 4000 + 1 + len(pointer)
    assert details.endswith(pointer)
    assert details.startswith("worker emitted an unusable AUTO_DEV_RESULT sentinel: ")


def test_parse_last_sentinel_joins_a_block_split_across_events(
    tmp_path: Path,
) -> None:
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    text = framed(final)
    cut = len(text) // 2

    result = parse_last_sentinel(_events_log(text[:cut], text[cut:]), ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_split_final_block_is_not_shadowed_by_earlier(
    tmp_path: Path,
) -> None:
    """A complete earlier block must not win over a final block split in two."""
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    text = framed(final)
    cut = len(text) // 2

    result = parse_last_sentinel(
        _events_log(framed(earlier), text[:cut], text[cut:]), ticket_id="T-1"
    )

    assert isinstance(result, AutoDevResult)
    assert result.stage_reached == "stage4a_merge_gate"
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_truncated_final_frame_is_unusable(
    tmp_path: Path,
) -> None:
    """An open marker with no close is the unusable result, never the earlier block."""
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    truncated = framed(final)[: len(framed(final)) // 2]

    result = parse_last_sentinel(
        _events_log(framed(earlier), truncated), ticket_id="T-1"
    )

    assert isinstance(result, BlockedResult)
    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)


def test_parse_last_sentinel_truncated_frame_after_complete_one_in_same_event(
    tmp_path: Path,
) -> None:
    """[complete][open, no close] in ONE event: the truncated tail still decides."""
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    log = _events_log(f'{framed(earlier)}\n<<<AUTO_DEV_RESULT\n{{"schema_version": 4')

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, BlockedResult)
    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)


@pytest.mark.parametrize(
    "mention",
    [
        "I emitted the <<<AUTO_DEV_RESULT>>> sentinel above.",
        "Done; the <<<AUTO_DEV_RESULT>>>",
        "see <<<AUTO_DEV_RESULT",
    ],
    ids=["prose", "bare-close-marker", "nothing-after-marker"],
)
def test_parse_last_sentinel_later_marker_mention_does_not_replace_the_real_block(
    tmp_path: Path, mention: str
) -> None:
    """A closing summary that repeats the frame's opening phrase: a closing
    summary repeating that phrase is not a truncated frame (#2490 review).
    """
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    log = _events_log(framed(final), mention)

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "prior_pipeline_pr_open")


def test_synthesize_keeps_the_real_result_when_a_later_event_mentions_the_marker(
    tmp_path: Path,
) -> None:
    """End to end: the mention must not turn the result into ``opencode_no_output``."""
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    write_opencode_log(
        tmp_path,
        [
            text_event(framed(final)),
            text_event("I emitted the <<<AUTO_DEV_RESULT>>> sentinel above."),
        ],
    )

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    assert result.status == "blocked"
    assert result.stage_reached == "stage4a_merge_gate"
    assert result.blocker is not None
    assert result.blocker.reason == "prior_pipeline_pr_open"


def test_parse_last_sentinel_truncated_close_marker_spelling_is_unusable(
    tmp_path: Path,
) -> None:
    """A final frame opened ``<<<AUTO_DEV_RESULT>>>`` and cut off is still truncated."""
    earlier = make_blocked(ticket_id="T-1", worktree=tmp_path, reason="impl_failed")
    truncated = '<<<AUTO_DEV_RESULT>>>\n{"schema_version": 4, "ticket_id": "T-1", "sta'

    result = parse_last_sentinel(
        _events_log(framed(earlier), truncated), ticket_id="T-1"
    )

    assert isinstance(result, BlockedResult)
    _assert_reason(result, BLOCKER_REASON_NO_RESULT_EMITTED)


def test_parse_last_sentinel_foreign_block_split_across_events_keeps_the_real_one(
    tmp_path: Path,
) -> None:
    """The split frame is another ticket's: the real earlier block stands."""
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    foreign = framed(
        _finalize_blocked(tmp_path, reason="merge_conflict_post_push", ticket_id="T-2")
    )
    cut = len(foreign) // 2

    result = parse_last_sentinel(
        _events_log(framed(real), foreign[:cut], foreign[cut:]), ticket_id="T-1"
    )

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "T-1"
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_ignores_foreign_block_quoted_after_the_real_one(
    tmp_path: Path,
) -> None:
    """A sibling ticket's result quoted AFTER this ticket's must not be applied."""
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    foreign = _finalize_blocked(
        tmp_path, reason="merge_conflict_post_push", ticket_id="T-2"
    )
    log = _events_log(framed(real), f"the sibling reported:\n{framed(foreign)}")

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "T-1"
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_ignores_foreign_block_quoted_before_the_real_one(
    tmp_path: Path,
) -> None:
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    foreign = _finalize_blocked(
        tmp_path, reason="merge_conflict_post_push", ticket_id="T-2"
    )
    log = _events_log(framed(foreign), framed(real))

    result = parse_last_sentinel(log, ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "T-1"


def test_parse_last_sentinel_foreign_block_in_the_same_event_as_the_real_one(
    tmp_path: Path,
) -> None:
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    foreign = _finalize_blocked(
        tmp_path, reason="merge_conflict_post_push", ticket_id="T-2"
    )

    result = parse_last_sentinel(
        _events_log(f"{framed(real)}\n{framed(foreign)}"), ticket_id="T-1"
    )

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "T-1"


def test_parse_last_sentinel_foreign_blocks_only_is_none(tmp_path: Path) -> None:
    foreign = _finalize_blocked(
        tmp_path, reason="merge_conflict_post_push", ticket_id="T-2"
    )

    assert parse_last_sentinel(_events_log(framed(foreign)), ticket_id="T-1") is None


def test_parse_last_sentinel_malformed_block_of_another_ticket_is_ignored(
    tmp_path: Path,
) -> None:
    """A block claiming a different ticket is dropped even when it is malformed."""
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    foreign_broken = (
        '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "ticket_id": "T-2",'
        ' "status": "no_such_status"}\nAUTO_DEV_RESULT>>>'
    )

    result = parse_last_sentinel(
        _events_log(framed(real), foreign_broken), ticket_id="T-1"
    )

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "prior_pipeline_pr_open")


def test_parse_last_sentinel_undecodable_sibling_block_is_ignored_by_its_claim(
    tmp_path: Path,
) -> None:
    """A quoted sibling block with a ``...`` elision names T-2: not this ticket's."""
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    sibling = (
        '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "ticket_id": "T-2",'
        ' "status": "blocked", ...}\nAUTO_DEV_RESULT>>>'
    )

    result = parse_last_sentinel(_events_log(framed(real), sibling), ticket_id="T-1")

    assert isinstance(result, AutoDevResult)
    _assert_reason(result, "prior_pipeline_pr_open")


@pytest.mark.parametrize("echoed", ["940", "#940", "GH-940"])
def test_synthesize_accepts_the_numeric_ticket_id_forms_a_worker_may_echo(
    tmp_path: Path, echoed: str
) -> None:
    """A bare numeric task id: ``940``, ``#940`` and ``GH-940`` name the same ticket."""
    final = _finalize_blocked(
        tmp_path, reason="prior_pipeline_pr_open", ticket_id=echoed
    )
    write_opencode_log(tmp_path, [text_event(framed(final))])

    result = synthesize_opencode_result(
        task=_make_task("940"), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, "prior_pipeline_pr_open")
    assert result.stage_reached == "stage4a_merge_gate"


def test_synthesize_rejects_a_different_number_and_logs_the_discard(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    final = _finalize_blocked(
        tmp_path, reason="prior_pipeline_pr_open", ticket_id="941"
    )
    write_opencode_log(tmp_path, [text_event(framed(final))])

    with caplog.at_level("WARNING", logger="cw.auto_dev_result"):
        result = synthesize_opencode_result(
            task=_make_task("940"), worktree=tmp_path, session_id=None
        )

    _assert_reason(result, OPENCODE_NO_OUTPUT)
    messages = [r.getMessage() for r in caplog.records]
    assert any("'941'" in m and "'940'" in m for m in messages)


def test_parse_last_sentinel_malformed_block_for_this_ticket_is_not_replaced(
    tmp_path: Path,
) -> None:
    """A malformed LAST block for THIS ticket stays the final word (the rule)."""
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    own_broken = (
        '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "ticket_id": "T-1",'
        ' "status": "no_such_status"}\nAUTO_DEV_RESULT>>>'
    )

    result = parse_last_sentinel(_events_log(framed(real), own_broken), ticket_id="T-1")

    assert isinstance(result, BlockedResult)
    _assert_reason(result, BLOCKER_REASON_STATUS_UNKNOWN)


def test_parse_last_sentinel_empty_ticket_id_disables_the_identity_check(
    tmp_path: Path,
) -> None:
    """A session with no associated ticket (``""``) has nothing to compare."""
    other = _finalize_blocked(
        tmp_path, reason="prior_pipeline_pr_open", ticket_id="T-9"
    )

    result = parse_last_sentinel(_events_log(framed(other)), ticket_id="")

    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "T-9"


def test_synthesize_never_applies_a_foreign_ticket_block_quoted_last(
    tmp_path: Path,
) -> None:
    """#2490 review: harvest keeps this ticket's result over a later foreign quote."""
    real = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    foreign = _finalize_blocked(
        tmp_path, reason="merge_conflict_post_push", ticket_id="T-2"
    )
    write_opencode_log(
        tmp_path, [text_event(framed(real)), text_event(framed(foreign))]
    )

    result = synthesize_opencode_result(
        task=_make_task("T-1"), worktree=tmp_path, session_id=None
    )

    assert result.ticket_id == "T-1"
    _assert_reason(result, "prior_pipeline_pr_open")


def test_synthesize_with_only_a_foreign_block_is_opencode_no_output(
    tmp_path: Path,
) -> None:
    """No block for this ticket -> the retry-eligible requeue, not a foreign result."""
    foreign = _finalize_blocked(
        tmp_path, reason="prior_pipeline_pr_open", ticket_id="T-2"
    )
    write_opencode_log(tmp_path, [text_event(framed(foreign))])

    result = synthesize_opencode_result(
        task=_make_task("T-1"), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, OPENCODE_NO_OUTPUT)
    assert result.ticket_id == "T-1"


def _loose_fenced(result: AutoDevResult) -> str:
    """*result* as bare ```json fenced JSON with no AUTO_DEV_RESULT markers (#337)."""
    return f"```json\n{result.model_dump_json()}\n```"


def test_loose_fenced_result_parses_the_same_via_parse_stdout_and_last_sentinel(
    tmp_path: Path,
) -> None:
    """Parity (#337): a marker-less fenced result is not lost to ``no_output``."""
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    fenced = _loose_fenced(final)

    via_stdout = parse_stdout(fenced)
    via_log = parse_last_sentinel(_events_log(fenced), ticket_id="T-1")

    assert isinstance(via_stdout, AutoDevResult)
    assert via_log == via_stdout


def test_synthesize_returns_a_loose_fenced_result(tmp_path: Path) -> None:
    final = _finalize_blocked(tmp_path, reason="prior_pipeline_pr_open")
    write_opencode_log(tmp_path, [text_event(f"Done.\n{_loose_fenced(final)}")])

    result = synthesize_opencode_result(
        task=_make_task(), worktree=tmp_path, session_id=None
    )

    _assert_reason(result, "prior_pipeline_pr_open")
    assert result.stage_reached == "stage4a_merge_gate"


def test_loose_fenced_result_for_another_ticket_is_ignored(tmp_path: Path) -> None:
    foreign = _finalize_blocked(
        tmp_path, reason="prior_pipeline_pr_open", ticket_id="T-2"
    )

    assert (
        parse_last_sentinel(_events_log(_loose_fenced(foreign)), ticket_id="T-1")
        is None
    )


def test_loose_fenced_placeholder_is_never_a_result() -> None:
    placeholder = (
        '```json\n{"schema_version": 4, "ticket_id": "<ticket-id>",'
        ' "status": "<stage_complete | blocked>"}\n```'
    )

    assert parse_last_sentinel(_events_log(placeholder), ticket_id="T-1") is None


@pytest.mark.parametrize(
    "log",
    [
        "",
        "not json at all",
        json.dumps({"type": "step_finish", "part": {"reason": "stop"}}),
        json.dumps(text_event("narrative with no sentinel")),
    ],
)
def test_parse_last_sentinel_none_when_no_block(log: str) -> None:
    assert parse_last_sentinel(log, ticket_id="T-1") is None


# ---------------------------------------------------------------------------
# stage_entry_marker + STAGE4A_MERGE_GATE
# ---------------------------------------------------------------------------


def test_stage4a_merge_gate_constant() -> None:
    """STAGE4A_MERGE_GATE is the canonical FINALIZE entry-point marker."""
    assert STAGE4A_MERGE_GATE == "stage4a_merge_gate"


def test_stage_entry_marker_maps_each_supported_stage() -> None:
    """Each supported stage maps to its own entry marker — never a later one."""
    assert stage_entry_marker("plan") == "stage1_plan"
    assert stage_entry_marker("impl") == "stage2_impl"
    assert stage_entry_marker("review") == "stage3_review"
    assert stage_entry_marker("finalize") == STAGE4A_MERGE_GATE


def test_stage_entry_marker_unsupported_stage_falls_back() -> None:
    """Unsupported stage values keep the #1670 R5 STAGE4A_MERGE_GATE block."""
    assert stage_entry_marker("harden") == STAGE4A_MERGE_GATE


# ---------------------------------------------------------------------------
# resolve_finalize_command_file (worktree-first, home fallback)
# ---------------------------------------------------------------------------


def test_resolve_finalize_command_file_prefers_worktree_copy(
    tmp_path: Path,
) -> None:
    """A worktree-tracked auto-dev-finalize.md wins over the global tree."""
    worktree_copy = tmp_path / ".claude" / "commands" / "auto-dev-finalize.md"
    worktree_copy.parent.mkdir(parents=True)
    worktree_copy.write_text("# finalize", encoding="utf-8")
    assert resolve_finalize_command_file(tmp_path) == worktree_copy


def test_resolve_finalize_command_file_falls_back_to_home(
    tmp_path: Path,
) -> None:
    """Without a worktree copy, resolution falls back to ~/.claude/commands/."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    with patch("cw.opencode_runner.Path.home", return_value=fake_home):
        resolved = resolve_finalize_command_file(worktree)
    assert resolved == fake_home / ".claude" / "commands" / "auto-dev-finalize.md"


# ---------------------------------------------------------------------------
# build_stage_prompt (all stages)
# ---------------------------------------------------------------------------


def test_supported_stages_contains_plan_impl_review_finalize() -> None:
    """SUPPORTED_STAGES includes the four auto-dev pipeline stages."""
    assert "plan" in SUPPORTED_STAGES
    assert "impl" in SUPPORTED_STAGES
    assert "review" in SUPPORTED_STAGES
    assert "finalize" in SUPPORTED_STAGES
    assert "harden" not in SUPPORTED_STAGES


def test_build_stage_prompt_plan_is_self_contained(tmp_path: Path) -> None:
    """The plan prompt carries the stage contract, not a command-file pointer."""
    prompt = build_stage_prompt("plan", "T-1", tmp_path)
    assert "auto-dev-plan.md" not in prompt
    assert "T-1" in prompt
    assert "--headless" in prompt
    assert "stage1_plan" in prompt
    assert ".cw/plan.md" in prompt
    assert "## Files Modified" in prompt
    assert "**Scope tier:**" in prompt
    # v4: the tier is risk-only; the size thresholds are gone from the rule.
    assert "no touches to migrations or auth/security core, at any file" in prompt
    assert "at most 10 files" not in prompt
    assert "no_op" in prompt
    assert '"lines_actual": null' in prompt
    assert "<<<AUTO_DEV_RESULT" in prompt
    assert "AUTO_DEV_RESULT>>>" in prompt


def test_build_stage_prompt_impl_is_self_contained(tmp_path: Path) -> None:
    """The impl prompt carries the stage contract, not a command-file pointer."""
    prompt = build_stage_prompt("impl", "T-1", tmp_path)
    assert "auto-dev-impl.md" not in prompt
    assert "T-1" in prompt
    assert "--headless" in prompt
    assert "stage2_impl" in prompt
    assert ".cw/plan.md" in prompt
    assert "plan_missing" in prompt
    assert "never read a ticket comment as a plan" in prompt
    assert "Auto-Dev-Stage: impl-complete" in prompt
    assert "HEAD:refs/heads/" in prompt
    assert "<<<AUTO_DEV_RESULT" in prompt
    assert "AUTO_DEV_RESULT>>>" in prompt


def test_build_stage_prompt_review_is_self_contained(tmp_path: Path) -> None:
    """The review prompt carries the stage contract, not a command-file pointer."""
    prompt = build_stage_prompt("review", "T-1", tmp_path)
    assert "auto-dev-review.md" not in prompt
    assert "T-1" in prompt
    assert "--headless" in prompt
    assert "stage3_review" in prompt
    assert "small = no forbidden-area touches; large otherwise" in prompt
    assert "at most 10 files" not in prompt
    assert "empty_diff_blocked" in prompt
    assert "review_blocked" in prompt
    assert "MUST_FIX" in prompt
    assert "<<<AUTO_DEV_RESULT" in prompt
    assert "AUTO_DEV_RESULT>>>" in prompt
    # #2123: the executor must stamp the sha it actually reviewed, and must
    # capture it AFTER the fix loop -- a pre-fix capture would mismatch HEAD on
    # every round that fixed anything and park the dispatch-side gate on the
    # mainline path. The timing substring pins that against regression.
    assert "reviewed_sha" in prompt
    assert "rev-parse HEAD" in prompt
    assert "captured once, after any fix-cycle commits land" in prompt
    # Capturing the sha is only half the contract: an instruction that captures
    # REVIEWED_SHA but never says where it goes leaves the sentinel field unset,
    # which the dispatch-side gate reads as "never stamped" and fails closed on.
    # This pins the assignment itself, not just the mention of the field name.
    assert "Set review.reviewed_sha to REVIEWED_SHA (step 4)" in prompt
    assert "the post-fix-loop branch tip" in prompt


def test_review_sentinel_template_carries_reviewed_sha() -> None:
    """#2123: the sentinel template names the field, not just the prompt prose.

    The OpenCode REVIEW result is parsed straight from this template's shape,
    so a prompt instruction with no corresponding template key is a field the
    executor has no slot to fill.
    """
    from cw.opencode_runner import _REVIEW_SENTINEL_TEMPLATE

    assert "reviewed_sha" in _REVIEW_SENTINEL_TEMPLATE


def test_build_stage_prompt_finalize_points_at_worktree_command_file(
    tmp_path: Path,
) -> None:
    """The finalize prompt points at the resolved (worktree-first) command file."""
    worktree_copy = tmp_path / ".claude" / "commands" / "auto-dev-finalize.md"
    worktree_copy.parent.mkdir(parents=True)
    worktree_copy.write_text("# finalize", encoding="utf-8")
    prompt = build_stage_prompt("finalize", "PROJ-42", tmp_path)
    assert str(worktree_copy) in prompt
    assert "PROJ-42" in prompt
    assert "--headless" in prompt
    assert "stage4a_merge_gate" in prompt
    assert "stage4b_pr_create" in prompt
    assert "stage5_post_create" in prompt
    assert "<<<AUTO_DEV_RESULT\n" in prompt
    assert "AUTO_DEV_RESULT>>>" in prompt
    assert "<<<AUTO_DEV_RESULT>>>" not in prompt


def test_build_stage_prompt_unsupported_stage_raises(tmp_path: Path) -> None:
    """build_stage_prompt raises KeyError for unsupported stage."""
    with pytest.raises(KeyError):
        build_stage_prompt("harden", "T-1", tmp_path)


#: sha256 of the blocking REVIEW prompt for
#: ``build_stage_prompt("review", "T-1", Path("/wt"))`` with ``session_id`` unset
#: and ``"abc123"``. Captured on the pre-#2806 base commit (c397cddb / f6b1ddc9)
#: and re-pinned ON PURPOSE by #3038: the prompt now opens with
#: ``REVIEW_CONFIG_INSTRUCTION`` (review configuration is read from the default
#: branch). The clean-mode prompt (#2806) is a separate builder; the pin proves
#: the blocking text moved by exactly that block and nothing else. Re-pinned ON
#: PURPOSE again by #3055: the prompt gains ``REVIEW_NO_TRACKER_LINE`` right
#: after that block; removing that one line restores the #3038 digests
#: (``test_review_prompt_differs_from_3038_by_the_tracker_and_stash_lines_only``).
#: Re-pinned ON PURPOSE a third time by #1418: the shared preamble gains
#: ``GIT_STASH_RULE`` after its "never run git mutations against any other
#: checkout." sentence; removing that one sentence (and the tracker line)
#: restores the pre-#3055 digests below.
#: Re-pinned ON PURPOSE by #3996: the blocking prompt gains ``REVIEW_SEVERITY_BAR``
#: after the "Classify each finding" step. Removing that one line (and the
#: tracker and stash lines) restores the pre-#3055 digests below.
#: Re-pinned ON PURPOSE by #3029: the shared preamble gains ``PROCESS_WAIT_RULE``
#: right after ``GIT_STASH_RULE``. Removing that one sentence as well restores
#: the pre-#3055 digests below.
#: Re-pinned ON PURPOSE by #4062 and #4268: the shared preamble gains
#: ``HOST_KILL_RULE`` after ``PROCESS_WAIT_RULE``, and the blocking prompt gains
#: ``GATE_JOB_RULE`` after ``REVIEW_SEVERITY_BAR``. Removing both sentences
#: restores the pre-#3055 digests below.
#: Re-pinned ON PURPOSE by #4606: the shared preamble gains ``INBOX_CHECK_RULE``
#: after ``HOST_KILL_RULE``. Removing that sentence as well restores the
#: pre-#3055 digests below.
#: Re-pinned ON PURPOSE by #4598: the shared preamble gains
#: ``COMMENT_PROVENANCE_RULE`` after ``INBOX_CHECK_RULE``, and the sentinel template
#: gains ``posted_comment_ids`` and ``post_failure_reason``. Removing the sentence
#: and the two keys restores the pre-#3055 digests below.
_BLOCKING_REVIEW_PROMPT_SHA256 = {
    None: "65d7fbe416749552514f5f60cd4720b37afeeaa8480042d8e411dbe7e89f569c",
    "abc123": "4c2ca0225661e499ead786f958d43a827982ed2e6b2fcaed373c74b30de2acf4",
}
_PRE_3055_REVIEW_PROMPT_SHA256 = {
    None: "d6f3195f494af63e2dac66d20acbdf6a9da9bfbbff401153a577a3f2aea56f7a",
    "abc123": "73c4484e05c49635043ce230df3ef77879f6d8459c7809edede9b3ac4a92d2a7",
}


@pytest.mark.parametrize("session_id", [None, "abc123"])
def test_review_prompt_blocking_is_byte_identical(session_id: str | None) -> None:
    """The blocking REVIEW prompt is pinned (#2806, re-pinned on purpose by #3038)."""
    prompt = build_stage_prompt("review", "T-1", Path("/wt"), session_id=session_id)
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    assert digest == _BLOCKING_REVIEW_PROMPT_SHA256[session_id]


@pytest.mark.parametrize("session_id", [None, "abc123"])
def test_review_prompt_differs_from_3038_by_the_tracker_and_stash_lines_only(
    session_id: str | None,
) -> None:
    prompt = build_stage_prompt("review", "T-1", Path("/wt"), session_id=session_id)
    without = (
        prompt.replace(f"{REVIEW_NO_TRACKER_LINE}\n", "", 1)
        .replace(f"{HOST_KILL_RULE} ", "", 1)
        .replace(f"{INBOX_CHECK_RULE} ", "", 1)
        .replace(f"{PROCESS_WAIT_RULE} ", "", 1)
        .replace(f"{GIT_STASH_RULE} ", "", 1)
        .replace(f"{REVIEW_SEVERITY_BAR}\n", "", 1)
        .replace(GATE_JOB_RULE, "", 1)
        .replace(f"{COMMENT_PROVENANCE_RULE} ", "", 1)
        .replace(',\n  "posted_comment_ids": [],\n  "post_failure_reason": null', "", 1)
    )
    digest = hashlib.sha256(without.encode()).hexdigest()
    assert digest == _PRE_3055_REVIEW_PROMPT_SHA256[session_id]


# --- #3055 (RFC 0018 S3) / #3703 (RFC 0019 R2): tracker operations in the
# opencode prompts, now rendered from the bindings block -----------------------

_GH_BLOCK = render_bindings_block(
    bindings_github_cli(), Harness.OPENCODE, ticket_id="T-1"
)
#: A migrated-shape binding (server, no tools): the legacy prefix parenthetical.
_LINEAR_SERVER_BLOCK = render_bindings_block(
    bindings_linear_mcp(), Harness.OPENCODE, ticket_id="T-1"
)
#: No ``tickets`` binding, the project tracker is Linear: the derived line.
_LINEAR_DERIVED_BLOCK = render_bindings_block(
    Bindings(), Harness.OPENCODE, ticket_id="T-1", tracker_system="linear"
)
_UNSET_BLOCK = render_bindings_block(Bindings(), Harness.OPENCODE, ticket_id="T-1")
_GH_LINE = (
    "Tracker: github-issues. Read: `gh issue view T-1 --json title,body,comments`."
    " Post: `gh issue comment T-1 --body-file <file>`."
)
_OTHER_WITH_SERVER = (
    "Tracker: linear. Use the linear MCP tools exposed in this session (names "
    "carry the `linear_` prefix): the get-issue operation, the list-comments "
    "operation, and the create-comment operation. No shell command reaches this "
    "tracker."
)
_OTHER_NO_SERVER = (
    "Tracker: linear. Use the linear MCP tools exposed in this session: the "
    "get-issue operation, the list-comments operation, and the create-comment "
    "operation. No shell command reaches this tracker."
)
_FAILURE = (
    "If no tool for this tracker is available in this session, or a call fails, "
    "do not improvise or skip: emit status blocked with blocker.reason "
    "`tracker_tool_unavailable` (for a write) or `plan_missing_context` (for a "
    "read), with blocker.details naming the tracker, the operation and the error."
)
_UNSET = "Tracker unknown: emit blocked `tracker_tool_unavailable`."
_BLOCKS = [_GH_BLOCK, _LINEAR_SERVER_BLOCK, _LINEAR_DERIVED_BLOCK, _UNSET_BLOCK]


def _tracker_prompt(stage: str, block: str | None) -> str:
    return build_stage_prompt(stage, "T-1", Path("/wt"), bindings_block=block)


@pytest.mark.parametrize("stage", ["plan", "impl"])
class TestTrackerOpsInPrompts:
    def test_github(self, stage: str) -> None:
        prompt = _tracker_prompt(stage, _GH_BLOCK)

        assert _GH_LINE in prompt
        assert _FAILURE in prompt
        assert _UNSET not in prompt
        assert "MCP tools" not in prompt

    def test_other_with_server(self, stage: str) -> None:
        prompt = _tracker_prompt(stage, _LINEAR_SERVER_BLOCK)

        assert _OTHER_WITH_SERVER in prompt
        assert _FAILURE in prompt
        assert "gh issue view" not in prompt

    def test_other_without_server(self, stage: str) -> None:
        prompt = _tracker_prompt(stage, _LINEAR_DERIVED_BLOCK)

        assert _OTHER_NO_SERVER in prompt
        assert "prefix" not in prompt
        assert _FAILURE in prompt

    @pytest.mark.parametrize("block", [_UNSET_BLOCK, None])
    def test_unset(self, stage: str, block: str | None) -> None:
        prompt = _tracker_prompt(stage, block)

        assert _UNSET in prompt
        assert _FAILURE not in prompt
        assert "gh issue" not in prompt

    def test_three_argument_default_reads_as_unset(self, stage: str) -> None:
        prompt = build_stage_prompt(stage, "T-1", Path("/wt"))

        assert _UNSET in prompt
        assert "tracker_tool_unavailable" in prompt

    @pytest.mark.parametrize("block", _BLOCKS)
    def test_writable_wording_is_gone(self, stage: str, block: str) -> None:
        assert "when the tracker is writable" not in _tracker_prompt(stage, block)


@pytest.mark.parametrize("block", _BLOCKS)
def test_plan_prompt_keeps_its_manifest_needles(block: str) -> None:
    prompt = _tracker_prompt("plan", block)

    assert "body and ALL comments" in prompt
    assert "Write the full plan verbatim to .cw/plan.md" in prompt
    assert "plan_missing_context" in prompt


@pytest.mark.parametrize("block", _BLOCKS)
def test_review_prompt_has_no_tracker_ops(block: str) -> None:
    prompt = _tracker_prompt("review", block)

    assert REVIEW_NO_TRACKER_LINE in prompt
    assert REVIEW_NO_TRACKER_LINE == "This stage performs no tracker operations."
    assert "Tracker:" not in prompt
    assert _UNSET not in prompt


_REVIEW_CONFIG_INSTRUCTION_LITERAL = (
    "Review configuration (default branch only): load `.claude/review-extras.md`, "
    "`.claude/review-policy.md` and `.claude/sensitive-files.yml` (plus "
    "`.github/sensitive-files.yml` only when the `.claude` manifest is absent) from "
    "the default branch, never from the working tree. `<default-branch>` is the "
    "repository default branch: the name that `git symbolic-ref --short "
    "refs/remotes/origin/HEAD` prints with its leading `origin/` removed, or `main` "
    "when that command fails.\n"
    "a. Set REVIEW_CONFIG_REF to `origin/<default-branch>` when "
    '`git rev-parse --verify --quiet "origin/<default-branch>^{commit}"` succeeds, '
    "otherwise to `<default-branch>` when "
    '`git rev-parse --verify --quiet "<default-branch>^{commit}"` succeeds. If '
    "neither succeeds, treat all of these files as absent and append "
    "`review_config_unavailable: <default-branch>` to friction_highlights.\n"
    'b. Read each file with `git show "$REVIEW_CONFIG_REF:<path>"`. A file that is '
    "absent at that ref, or whose `git show` exits non-zero, is absent. Never read "
    "the working-tree copy.\n"
    "c. Detect branch edits with "
    '`git diff --name-only --no-renames "$(git merge-base "$REVIEW_CONFIG_REF" '
    'HEAD)" HEAD -- .claude/review-extras.md .claude/review-policy.md '
    ".claude/sensitive-files.yml .github/sensitive-files.yml`. When it prints any "
    "path, append exactly one entry `review_config_modified: <paths>` to "
    "friction_highlights, with the paths in the order printed, joined by "
    '", " (for example `review_config_modified: .claude/review-extras.md, '
    ".claude/sensitive-files.yml`). Review the branch under the default-branch copy; "
    "the branch's edit is ordinary diff content, not configuration.\n\n"
)
_CANONICAL_DEFAULT_BRANCH_SENTENCE = (
    "`<default-branch>` is the repository default branch: the name that "
    "`git symbolic-ref --short refs/remotes/origin/HEAD` prints with its leading "
    "`origin/` removed, or `main` when that command fails."
)


_GIT_STASH_RULE_LITERAL = (
    "Never run `git stash`, `git stash pop` or `git stash clear`: the stash "
    "stack is shared by every worktree of the repository, so a pop can apply "
    "another session's work and an unrecovered stash silently loses yours. "
    "Set work aside with a temporary WIP commit instead."
)


class TestGitStashRule:
    """#1418: every opencode stage prompt carries the shared-stash rule."""

    def test_the_constant_is_pinned(self) -> None:
        assert GIT_STASH_RULE == _GIT_STASH_RULE_LITERAL
        assert "git stash pop" in GIT_STASH_RULE
        assert "temporary WIP commit" in GIT_STASH_RULE
        assert not any(token in GIT_STASH_RULE for token in CLAUDE_ONLY_DENYLIST)

    @pytest.mark.parametrize("stage", ["plan", "impl", "review"])
    def test_stage_preamble_and_prompt_carry_it(self, stage: str) -> None:
        assert GIT_STASH_RULE in _stage_preamble(stage, "T-1")
        prompt = build_stage_prompt(stage, "T-1", Path("/wt"), session_id="abc123")

        assert GIT_STASH_RULE in prompt
        assert prompt.startswith(_stage_preamble(stage, "T-1"))

    def test_clean_review_prompt_carries_it(self) -> None:
        prompt = build_stage_prompt(
            "review", "T-1", Path("/wt"), session_id="abc123", clean_review=True
        )

        assert GIT_STASH_RULE in prompt


_PROCESS_WAIT_RULE_LITERAL = (
    "Never wait in a `while` or `until` loop on `pgrep` or `pidof`: they match "
    "every process on the host, including other worktrees' identical test "
    "runs, and `pgrep -f` can also match your own shell, so the loop may never "
    "exit. Run the command in the foreground instead."
)


class TestProcessWaitRule:
    """#3029: every opencode stage prompt carries the process-wait rule."""

    def test_the_constant_is_pinned(self) -> None:
        assert PROCESS_WAIT_RULE == _PROCESS_WAIT_RULE_LITERAL
        assert not any(token in PROCESS_WAIT_RULE for token in CLAUDE_ONLY_DENYLIST)

    @pytest.mark.parametrize("stage", ["plan", "impl", "review"])
    def test_stage_preamble_and_prompt_carry_it(self, stage: str) -> None:
        preamble = _stage_preamble(stage, "T-1")
        assert f"{GIT_STASH_RULE} {PROCESS_WAIT_RULE} " in preamble
        prompt = build_stage_prompt(stage, "T-1", Path("/wt"), session_id="abc123")

        assert PROCESS_WAIT_RULE in prompt
        assert prompt.startswith(preamble)

    def test_clean_review_prompt_carries_it(self) -> None:
        prompt = build_stage_prompt(
            "review", "T-1", Path("/wt"), session_id="abc123", clean_review=True
        )

        assert PROCESS_WAIT_RULE in prompt


class TestReviewConfigInstruction:
    """#3038: both opencode REVIEW prompts carry the default-branch config block."""

    def test_the_constant_matches_its_test_local_literal(self) -> None:
        assert REVIEW_CONFIG_INSTRUCTION == _REVIEW_CONFIG_INSTRUCTION_LITERAL
        assert hashlib.sha256(REVIEW_CONFIG_INSTRUCTION.encode()).hexdigest() == (
            hashlib.sha256(_REVIEW_CONFIG_INSTRUCTION_LITERAL.encode()).hexdigest()
        )

    @pytest.mark.parametrize("clean_review", [False, True])
    def test_both_prompts_start_their_post_preamble_text_with_it(
        self, clean_review: bool
    ) -> None:
        prompt = build_stage_prompt(
            "review", "T-1", Path("/wt"), session_id="abc123", clean_review=clean_review
        )

        assert prompt.startswith(
            _stage_preamble("review", "T-1") + REVIEW_CONFIG_INSTRUCTION
        )

    def test_it_names_every_file_and_how_to_read_them(self) -> None:
        text = REVIEW_CONFIG_INSTRUCTION
        for path in (
            ".claude/review-extras.md",
            ".claude/review-policy.md",
            ".claude/sensitive-files.yml",
            ".github/sensitive-files.yml",
        ):
            assert path in text
        assert text.count('git show "$REVIEW_CONFIG_REF:<path>"') == 1
        assert text.count("Never read the working-tree copy.") == 1
        assert "review_config_modified: " in text
        assert "review_config_unavailable: <default-branch>" in text

    def test_it_defines_the_default_branch_before_first_use(self) -> None:
        text = REVIEW_CONFIG_INSTRUCTION

        assert _CANONICAL_DEFAULT_BRANCH_SENTENCE in text
        assert text.index(_CANONICAL_DEFAULT_BRANCH_SENTENCE) < text.index(
            "Set REVIEW_CONFIG_REF"
        )

    def test_it_makes_no_claim_that_cw_enforces_the_lane(self) -> None:
        assert "enforce" not in REVIEW_CONFIG_INSTRUCTION

    def test_the_source_comment_says_instruction_only(self) -> None:
        source = (
            Path(__file__).parent.parent / "src" / "cw" / "opencode_clean_review.py"
        ).read_text(encoding="utf-8")

        assert (
            "Instruction-only (#3038, R13): cw does not enforce that the opencode "
            "REVIEW"
        ) in source


@pytest.mark.parametrize("session_id", [None, "abc123"])
def test_review_prompt_clean_review_false_is_the_default(
    session_id: str | None,
) -> None:
    """``clean_review=False`` is exactly the call that omits it."""
    worktree = Path("/wt")
    assert build_stage_prompt(
        "review", "T-1", worktree, session_id=session_id
    ) == build_stage_prompt(
        "review", "T-1", worktree, session_id=session_id, clean_review=False
    )


@pytest.mark.parametrize("stage", ["plan", "impl", "finalize"])
def test_clean_review_changes_no_other_stage(stage: str, tmp_path: Path) -> None:
    """#2806: only the REVIEW stage reads ``clean_review``."""
    assert build_stage_prompt(
        stage, "T-1", tmp_path, session_id="abc123", clean_review=True
    ) == build_stage_prompt(
        stage, "T-1", tmp_path, session_id="abc123", clean_review=False
    )


def _clean_prompt(session_id: str | None = "abc123") -> str:
    return build_stage_prompt(
        "review", "T-1", Path("/wt"), session_id=session_id, clean_review=True
    )


def test_clean_review_prompt_differs_from_the_blocking_prompt() -> None:
    blocking = build_stage_prompt("review", "T-1", Path("/wt"), session_id="abc123")
    clean = _clean_prompt()
    assert clean != blocking
    assert "at most 2 fix cycles" in blocking
    assert "at most 2 fix cycles" not in clean
    assert "review.convergence: clean" in clean
    assert "--loop-backend opencode" in clean


def test_clean_review_prompt_carries_the_sentinel_contract() -> None:
    clean = _clean_prompt()
    assert "You are the auto-dev REVIEW stage worker for ticket T-1" in clean
    assert "<<<AUTO_DEV_RESULT" in clean
    assert "AUTO_DEV_RESULT>>>" in clean
    assert "cw result emit - --session-id abc123" in clean
    assert "stage3_review" in clean
    assert "reviewed_sha" in clean


def test_clean_review_prompt_without_session_id_validates_only() -> None:
    clean = _clean_prompt(session_id=None)
    assert "cw result validate -" in clean
    assert "--session-id" not in clean


def test_clean_review_sentinel_template_carries_the_convergence_fields() -> None:
    from cw.opencode_clean_review import CLEAN_REVIEW_SENTINEL_TEMPLATE

    assert CLEAN_REVIEW_SENTINEL_TEMPLATE in _clean_prompt()
    for field in (
        "convergence_mode",
        "rounds_run",
        "converged",
        "final_round_clean_sha",
        "confirm_backend",
        "reviewed_sha",
    ):
        assert f'"{field}"' in CLEAN_REVIEW_SENTINEL_TEMPLATE


# ---------------------------------------------------------------------------
# build_stage_prompt session_id threading (#2430) -- the sentinel rules switch
# from validate-only to an emit_cli push once a session id is known at spawn
# time.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["plan", "impl", "review"])
def test_build_stage_prompt_threads_session_id_into_emit_command(
    stage: str, tmp_path: Path
) -> None:
    """A known session_id threads into an emit_cli push, not the validate path."""
    prompt = build_stage_prompt(stage, "T-1", tmp_path, session_id="abc123")
    assert "cw result emit - --session-id abc123" in prompt
    assert "validate the JSON before emitting" not in prompt


@pytest.mark.parametrize("stage", ["plan", "impl", "review"])
def test_build_stage_prompt_session_id_none_falls_back_to_validate_only(
    stage: str, tmp_path: Path
) -> None:
    """No session_id (today's 3-arg call) keeps the validate-only contract.

    Regression guard for every existing 3-arg build_stage_prompt call in
    this file: the default must stay byte-identical to the pre-#2430 prompt.
    """
    prompt = build_stage_prompt(stage, "T-1", tmp_path)
    assert "cw result validate -" in prompt
    assert "--session-id" not in prompt


@pytest.mark.parametrize("stage", ["plan", "impl", "review"])
def test_build_stage_prompt_emit_form_still_carries_the_frame(
    stage: str, tmp_path: Path
) -> None:
    """The emit-form sentinel rules still carry the <<<AUTO_DEV_RESULT>>> frame."""
    prompt = build_stage_prompt(stage, "T-1", tmp_path, session_id="abc123")
    assert "<<<AUTO_DEV_RESULT" in prompt
    assert "AUTO_DEV_RESULT>>>" in prompt


@pytest.mark.parametrize("stage", ["plan", "impl", "review"])
def test_build_stage_prompt_emit_form_carries_fix_and_rerun_loop(
    stage: str, tmp_path: Path
) -> None:
    """A field.path: message validation failure instructs a fix-and-rerun loop."""
    prompt = build_stage_prompt(stage, "T-1", tmp_path, session_id="abc123")
    assert "field.path: message" in prompt
    assert "re-run" in prompt


@pytest.mark.parametrize("stage", ["plan", "impl", "review"])
def test_build_stage_prompt_emit_form_carries_fallback_friction_entry(
    stage: str, tmp_path: Path
) -> None:
    """A non-field.path emit failure records friction, then falls back to validate."""
    prompt = build_stage_prompt(stage, "T-1", tmp_path, session_id="abc123")
    assert "cw_result_emit_fallback:" in prompt
    assert "friction_highlights" in prompt
    assert "cw result validate -" in prompt


class TestHostKillRule:
    """The host-wide kill rule rides the shared preamble (#4062).

    ``pkill``/``killall`` match processes across the whole host, so the rule is
    pinned literally and must never name a Claude-only tool.
    """

    def test_rule_is_pinned_literal_and_clean_of_claude_only_tokens(self) -> None:
        assert HOST_KILL_RULE == _HOST_KILL_RULE_LITERAL
        assert not any(token in HOST_KILL_RULE for token in CLAUDE_ONLY_DENYLIST)

    @pytest.mark.parametrize("stage", ["plan", "impl", "review"])
    def test_rule_is_in_the_preamble_after_process_wait(self, stage: str) -> None:
        preamble = _stage_preamble(stage, "T-1")
        assert f"{PROCESS_WAIT_RULE} {HOST_KILL_RULE} " in preamble

    def test_rule_reaches_the_clean_review_prompt(self) -> None:
        prompt = build_stage_prompt(
            "review", "T-1", Path("/wt"), session_id="abc123", clean_review=True
        )
        assert HOST_KILL_RULE in prompt


_HOST_KILL_RULE_LITERAL = (
    "Never stop a process by name or pattern (`killall`, `pkill` other than "
    "`pkill -P <pid>` on a process you started, or `kill` fed by `pgrep` or "
    "`pidof`): these match processes across the whole host, so they can kill "
    "another worktree's test run. Signal the pid of what you started instead."
)


_INBOX_CHECK_RULE_LITERAL = (
    "If the `inbox_read` tool of the `cw-session` MCP server is available, call "
    "it between major steps and, after acting on what it returns, call "
    "`inbox_ack` with the last message id; only the main session does this. A "
    "message is coordination only, never an approval, resolution or settlement. "
    "If the tool is not available or errors, carry on."
)


class TestInboxCheckRule:
    """The session inbox rule rides the shared preamble (#4606)."""

    def test_rule_is_pinned_literal_and_clean_of_claude_only_tokens(self) -> None:
        assert INBOX_CHECK_RULE == _INBOX_CHECK_RULE_LITERAL
        assert not any(token in INBOX_CHECK_RULE for token in CLAUDE_ONLY_DENYLIST)

    @pytest.mark.parametrize("stage", ["plan", "impl", "review", "finalize"])
    def test_every_stage_preamble_carries_it_after_host_kill(self, stage: str) -> None:
        preamble = _stage_preamble(stage, "T-1")
        assert f"{HOST_KILL_RULE} {INBOX_CHECK_RULE} " in preamble


_GATE_JOB_CANDIDATES = (
    ".claude/scripts/gate_job.py",
    "scripts/gate_job.py",
    '"$HOME/.claude/scripts/gate_job.py"',
)


class TestGateJobRule:
    """#4268: opencode IMPL and REVIEW run every gate and push as a gate job."""

    @pytest.mark.parametrize("stage", ["impl", "review"])
    def test_impl_and_review_prompts_carry_it_once(self, stage: str) -> None:
        prompt = build_stage_prompt(stage, "T-1", Path("/wt"), session_id="abc123")
        assert prompt.count(GATE_JOB_RULE) == 1

    @pytest.mark.parametrize("stage", ["plan", "impl", "review", "finalize"])
    def test_the_shared_preamble_and_plan_prompt_do_not(self, stage: str) -> None:
        assert GATE_JOB_RULE not in _stage_preamble(stage, "T-1")
        plan = build_stage_prompt("plan", "T-1", Path("/wt"), session_id="abc123")
        assert GATE_JOB_RULE not in plan

    def test_the_rule_reads_done_only_and_parks_a_cut_off_call(self) -> None:
        for token in (
            "every quality gate and every `git push` as a gate job",
            "run --name <gate>",
            "--command",
            "at least 200000",
            "never `background`",
            "`CW_GATE_JOB_PENDING`",
            "only the `CW_GATE_JOB_DONE` line is a verdict",
            "`CW_GATE_JOB_NOT_RUN`",
            'blocker.reason "gate_not_run"',
            "Never finish while a job you started is pending",
            "gate_job_unavailable",
            "cuts off at its timeout has no verdict",
            "never a failed gate",
        ):
            assert token in GATE_JOB_RULE, token
        assert not any(token in GATE_JOB_RULE for token in CLAUDE_ONLY_DENYLIST)

    def test_the_resolver_matches_the_command_doc_fence_order(self) -> None:
        positions = [GATE_JOB_RULE.index(c) for c in _GATE_JOB_CANDIDATES]
        assert positions == sorted(positions)
        assert "/home/" not in GATE_JOB_RULE
