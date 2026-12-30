"""Unit tests for cw.reconcile._shared — transcript/sentinel state detection.

Roster/drift detection, transcript liveness + staleness, locate-session,
backfill, sentinel parsing, salvage-terminal status classification, and
_detect_post_review_clean (R6).
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
import os
import subprocess
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import freezegun
import pytest
import yaml

from cw._util import claude_project_dir
from cw.auto_dev_result import (
    AutoDevResult,
    BlockedResult,
    parse_stdout,
)
from cw.config import (
    load_state,
    save_state,
)
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.exceptions import (
    ConfigValidationError,
    CwError,
    UnknownClientError,
    WorktreeError,
)
from cw.models import (
    HOOK_CONTEXT_RELATIVE_PATH,
    ClientConfig,
    CompletionReason,
    CwState,
    DevQueueStore,
    LastResultSource,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Session,
    SessionPurpose,
    SessionStatus,
    TicketTask,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.reconcile import (
    _STAGE_REVIEW_COMPLETE,
    SPAWN_GRACE_SECONDS,
    _claude_agents_json,
    _has_terminal_sentinel,
    compute_drift,
    reconcile,
)
from cw.reconcile._shared import (
    WorktreeProbeError,
    _stamp_sentinel_partial_route_consumed,
    holds_staged_emit_result,
)
from cw.reconcile._shared import _roster as _roster_module
from cw.reconcile._shared._roster import (
    CLAUDE_AGENTS_TIMEOUT_SECONDS,
    ROSTER_REGISTRATION_SLACK_SECONDS,
    session_may_postdate_roster,
)
from cw.worktree import (
    BranchLookupError,
    DetachedHead,
    NotARepository,
    OnBranch,
    ProbeUnavailable,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._dirty_check_helpers import (
    revert_completed_silent_prefetched,
    revert_timed_out_prefetched,
)
from tests._reconcile_helpers import (
    _MALFORMED_SENTINEL_BLOCK,
    _MALFORMED_SENTINEL_RECORD,
    PROVIDER_OVERLOAD_TEXT,
    SCOPE_GUARD_FILES,
    SCOPE_GUARD_LINES,
    _inflate_scope,
    _make_stale_base_repo,
    _make_terminal_payload,
    _malformed_parse_warning_count,
    _mk_daemon_session_with_worktree,
    _mk_headless_daemon_session,
    _mk_session,
    _notification_record,
    _shipped_salvage_payload,
    _stage_complete_payload,
    _ul_record,
    _write_agent_spawn_stamp,
    _write_idle_transcript_with_text,
    _write_salvage_transcript,
    _write_transcript_records,
    stub_worktree_probe,
)
from tests._shared.git_repos import git_in
from tests._shared.session_seeding import _make_daemon_session
from tests._shared.stop_hook_context import _write_idle_transcript

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.worktree import BranchProbe

# The real dirty helper's three seams (#2662).
_BRANCH_SEAM = "cw.reconcile._deps.probe_checked_out_branch"
# Every git call the branch probe makes resolves ``subprocess.run`` here.
_GIT_SUBPROCESS_RUN = "cw.worktree._git.subprocess.run"
_CLIENT_SEAM = "cw.reconcile._shared._worktree_evidence.get_client"
_UNSAVED_SEAM = "cw.reconcile._shared._worktree_evidence.unsaved_work_reason"
_UNRESOLVED = (
    "dirty check unavailable: checked-out branch could not be resolved"
    " (detached HEAD or not a git worktree)"
)


def _raiser(exc: BaseException) -> Callable[..., object]:
    """A stand-in for any seam that raises *exc* when called."""

    def _raise(*_args: object, **_kwargs: object) -> object:
        raise exc

    return _raise


def test_claude_agents_json_parses_subprocess_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_claude_agents_json parses the subprocess output and returns a list."""
    import json as _json

    fake_output = _json.dumps([{"sessionId": "abc12345"}, {"sessionId": "def67890"}])

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        class _Result:
            stdout = fake_output
            returncode = 0

        return _Result()

    monkeypatch.setattr("cw.reconcile._shared._roster.subprocess.run", _fake_run)
    result = _claude_agents_json()
    assert result == [{"sessionId": "abc12345"}, {"sessionId": "def67890"}]


def test_claude_agents_json_returns_empty_on_non_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_claude_agents_json returns [] when daemon output is not a list."""
    import json as _json

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        class _Result:
            stdout = _json.dumps({"error": "not a list"})
            returncode = 0

        return _Result()

    monkeypatch.setattr("cw.reconcile._shared._roster.subprocess.run", _fake_run)
    result = _claude_agents_json()
    assert result == []


def test_claude_agents_json_passes_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_claude_agents_json passes a timeout= kwarg to subprocess.run (#1230).

    An unbounded `claude agents --json` call wedges the tick on any CLI hang;
    the timeout is the guard against that. Since #2550 the call runs lockless
    only, and the timeout is the named ``CLAUDE_AGENTS_TIMEOUT_SECONDS``.
    """
    captured_kwargs: dict[str, object] = {}

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        captured_kwargs.update(kwargs)

        class _Result:
            stdout = "[]"
            returncode = 0

        return _Result()

    monkeypatch.setattr("cw.reconcile._shared._roster.subprocess.run", _fake_run)
    _claude_agents_json()
    assert "timeout" in captured_kwargs
    assert captured_kwargs["timeout"] == CLAUDE_AGENTS_TIMEOUT_SECONDS
    assert CLAUDE_AGENTS_TIMEOUT_SECONDS == 10.0


def test_claude_agents_timeout_is_a_named_module_constant() -> None:
    """#2550: the timeout is a module-level float, and ``_claude_agents_json``
    passes it by name: no bare numeric ``timeout=`` literal is left."""
    assert isinstance(vars(_roster_module)["CLAUDE_AGENTS_TIMEOUT_SECONDS"], float)
    tree = ast.parse(textwrap.dedent(inspect.getsource(_claude_agents_json)))
    timeouts = [
        kw.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for kw in node.keywords
        if kw.arg == "timeout"
    ]
    assert len(timeouts) == 1
    (value,) = timeouts
    assert isinstance(value, ast.Name)
    assert value.id == "CLAUDE_AGENTS_TIMEOUT_SECONDS"


def test_compute_drift_registration_slack_protects_a_resumed_session() -> None:
    """#2550 registration slack: a resume rewrites ``surface_ref`` and stamps
    ``surface_bound_at`` without moving ``started_at``; a ref the roster snapshot
    may predate is not a phantom."""
    captured = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
    now = captured + timedelta(seconds=15)
    old_start = captured - timedelta(hours=2)
    resumed = _mk_session("resumed", "new-ref", started_at=old_start).model_copy(
        update={"surface_bound_at": captured + timedelta(seconds=1)}
    )
    just_inside = _mk_session("inside", "in-ref", started_at=old_start).model_copy(
        update={
            "surface_bound_at": captured
            - timedelta(seconds=ROSTER_REGISTRATION_SLACK_SECONDS)
        }
    )
    state = CwState(sessions=[resumed, just_inside])

    assert set(compute_drift(state, set(), now=now).phantom_session_ids) == {
        "resumed",
        "inside",
    }
    report = compute_drift(state, set(), now=now, roster_captured_at=captured)
    assert report.phantom_session_ids == []


def test_compute_drift_registration_slack_still_flags_an_old_session() -> None:
    """Started and resumed before ``captured_at - slack``: still a phantom."""
    captured = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
    before = captured - timedelta(seconds=ROSTER_REGISTRATION_SLACK_SECONDS + 0.5)
    old = _mk_session(
        "old", "gone-ref", started_at=captured - timedelta(hours=2)
    ).model_copy(update={"surface_bound_at": before})
    never_resumed = _mk_session(
        "never", "gone-too", started_at=captured - timedelta(hours=2)
    )
    state = CwState(sessions=[old, never_resumed])

    report = compute_drift(
        state, set(), now=captured + timedelta(seconds=5), roster_captured_at=captured
    )

    assert report.phantom_session_ids == ["old", "never"]


def test_compute_drift_registration_slack_uses_started_at_when_never_resumed() -> None:
    captured = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
    spawned = _mk_session(
        "spawned", "new-ref", started_at=captured - timedelta(seconds=5)
    )
    state = CwState(sessions=[spawned])

    report = compute_drift(
        state, set(), now=captured + timedelta(seconds=60), roster_captured_at=captured
    )

    assert report.phantom_session_ids == []


_CAPTURED_AT = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
_SLACK = timedelta(seconds=ROSTER_REGISTRATION_SLACK_SECONDS)
_OLD_START = _CAPTURED_AT - timedelta(hours=2)


@pytest.mark.parametrize(
    ("captured_at", "update", "expected"),
    [
        pytest.param(None, {"started_at": _CAPTURED_AT}, False, id="no-capture"),
        pytest.param(
            _CAPTURED_AT,
            {"started_at": _CAPTURED_AT - _SLACK + timedelta(seconds=1)},
            True,
            id="started-within-slack",
        ),
        pytest.param(
            _CAPTURED_AT,
            {"started_at": _OLD_START, "surface_bound_at": _CAPTURED_AT - _SLACK},
            True,
            id="resumed-at-slack-edge",
        ),
        pytest.param(
            _CAPTURED_AT,
            {"started_at": _OLD_START, "surface_bound_at": _CAPTURED_AT},
            True,
            id="bound-at-capture",
        ),
        pytest.param(
            _CAPTURED_AT,
            {"started_at": _CAPTURED_AT + timedelta(seconds=3)},
            True,
            id="started-after-capture",
        ),
        pytest.param(
            _CAPTURED_AT,
            {
                "started_at": _OLD_START,
                "surface_bound_at": _CAPTURED_AT - _SLACK - timedelta(seconds=1),
            },
            False,
            id="before-slack",
        ),
    ],
)
def test_session_may_postdate_roster_matrix(
    captured_at: datetime | None, update: dict[str, object], expected: bool
) -> None:
    """#3340: one public predicate owns the ``None`` rule, the slack cutoff
    and the ``max()`` fold over the session's birth stamps."""
    session = _mk_session("s", "ref").model_copy(update=update)
    assert session_may_postdate_roster(session, captured_at) is expected


def test_compute_drift_spares_a_session_bound_after_capture_despite_old_start() -> None:
    """#3339: a fresh spawn stamps ``started_at`` before its unbounded
    ``spawn_bg`` and appends the row only afterwards, so ``surface_bound_at``
    (the append time) is the ref's birth; a control bound before the slack
    is still a phantom."""
    bound_after = _mk_session("bound", "new-ref", started_at=_OLD_START).model_copy(
        update={"surface_bound_at": _CAPTURED_AT + timedelta(seconds=1)}
    )
    bound_before = _mk_session("control", "gone-ref", started_at=_OLD_START).model_copy(
        update={"surface_bound_at": _CAPTURED_AT - _SLACK - timedelta(seconds=1)}
    )
    state = CwState(sessions=[bound_after, bound_before])

    report = compute_drift(
        state,
        set(),
        now=_CAPTURED_AT + timedelta(seconds=5),
        roster_captured_at=_CAPTURED_AT,
    )

    assert report.phantom_session_ids == ["control"]


def test_compute_drift_empty_state_returns_empty_report() -> None:
    state = CwState()
    report = compute_drift(state, set())
    assert report.phantom_session_ids == []


def test_compute_drift_flags_active_session_with_missing_surface() -> None:
    state = CwState(sessions=[_mk_session("s1", "missing-ref")])
    report = compute_drift(state, set())
    assert report.phantom_session_ids == ["s1"]


def test_compute_drift_ignores_backgrounded_completed_and_refless() -> None:
    state = CwState(
        sessions=[
            _mk_session("s-bg", "ref1", status=SessionStatus.BACKGROUNDED),
            _mk_session("s-done", "ref2", status=SessionStatus.COMPLETED),
            _mk_session("s-noref", None, status=SessionStatus.ACTIVE),
        ]
    )
    report = compute_drift(state, set())
    assert report.phantom_session_ids == []


def test_compute_drift_respects_live_set() -> None:
    live_ref = "live-short-id"
    state = CwState(
        sessions=[
            _mk_session("alive", live_ref),
            _mk_session("dead", "gone"),
        ]
    )
    report = compute_drift(state, {live_ref})
    assert report.phantom_session_ids == ["dead"]


def test_compute_drift_native_daemon_live_set_counts_as_alive() -> None:
    """A surface_ref present in the native daemon's roster is not phantom.

    Daemon-origin workers spawned via ``claude --bg`` store the short
    Claude session id as ``surface_ref``. Reconcile must consider them
    alive via the native roster even though no multiplexer adapter is used.
    """
    daemon = FakeNativeDaemonClient()
    native_ref = daemon.spawn_bg(cwd=Path("/tmp"), prompt="x")
    native_live = {native_ref}
    state = CwState(
        sessions=[
            _mk_session("native-alive", native_ref),
            _mk_session("native-dead", "no-such-short-id"),
        ]
    )
    report = compute_drift(state, native_live)
    assert report.phantom_session_ids == ["native-dead"]


def test_compute_drift_spawn_grace_window_protects_fresh_sessions() -> None:
    """Sessions younger than SPAWN_GRACE_SECONDS are not reaped as phantom.

    Regression test for #271: ``claude --bg`` spawn → daemon roster
    registration is async. A reconcile call in the same dispatch tick as
    the spawn would otherwise see the not-yet-registered session as a
    phantom and reap it within 1 second. Real-world latency observed
    2026-05-26: 0.3-1.5s between spawn and roster registration.
    """
    now = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
    fresh = _mk_session("fresh", "fresh-ref", started_at=now - timedelta(seconds=2))
    old = _mk_session("old", "old-ref", started_at=now - timedelta(seconds=120))
    state = CwState(sessions=[fresh, old])

    # native_live is empty (both refs missing from daemon roster)
    report = compute_drift(state, set(), now=now)

    # Only the old one is reaped; the fresh one is in the grace window.
    assert report.phantom_session_ids == ["old"]


def test_compute_drift_grace_expires_after_spawn_grace_seconds() -> None:
    """A session just past SPAWN_GRACE_SECONDS is eligible for phantom-reaping."""
    now = datetime(2026, 5, 26, 12, 0, 0, tzinfo=UTC)
    just_expired = _mk_session(
        "expired",
        "expired-ref",
        started_at=now - timedelta(seconds=SPAWN_GRACE_SECONDS + 1),
    )
    state = CwState(sessions=[just_expired])
    report = compute_drift(state, set(), now=now)
    assert report.phantom_session_ids == ["expired"]


def test_compute_drift_empty_live_set_from_both_backends_is_reconciled() -> None:
    """Empty live set: every ACTIVE/IDLE session with a surface_ref is
    phantom. The reconciler trusts the backend; callers who want
    "don't touch state when daemon is down" must guard before calling.
    """
    state = CwState(
        sessions=[
            _mk_session("s1", "r1"),
            _mk_session("s2", "r2", status=SessionStatus.IDLE),
        ]
    )
    report = compute_drift(state, set())
    assert set(report.phantom_session_ids) == {"s1", "s2"}


def test_compute_drift_skips_orchestrate_purpose_session() -> None:
    """ORCHESTRATE sessions are excluded from phantom detection (R5 guard).

    ORCHESTRATE binding sessions have no live worker process by design,
    so they must never be classified as phantoms.
    """
    state = CwState(
        sessions=[
            _mk_session("orch1", "missing-ref", purpose=SessionPurpose.ORCHESTRATE),
        ]
    )
    report = compute_drift(state, set())
    assert report.phantom_session_ids == []


def test_compute_drift_still_flags_impl_phantom_with_orchestrate_present() -> None:
    """ORCHESTRATE guard does not suppress IMPL phantom detection."""
    state = CwState(
        sessions=[
            _mk_session("orch1", "missing-ref", purpose=SessionPurpose.ORCHESTRATE),
            _mk_session("impl1", "also-missing"),
        ]
    )
    report = compute_drift(state, set())
    assert report.phantom_session_ids == ["impl1"]


def test_has_terminal_sentinel_unit(
    tmp_config_dir: Path,
) -> None:
    """_has_terminal_sentinel returns True only for dicts with a 'status' key."""
    base = Session(
        id="unit-sentinel",
        name="client-a/unit-sentinel",
        client="client-a",
        purpose=SessionPurpose.IMPL,
        status=SessionStatus.ACTIVE,
        workspace_path=Path("/tmp/ws"),
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )

    base.last_result = {"status": "shipped"}
    assert _has_terminal_sentinel(base) is True

    base.last_result = {"status": "blocked", "blocker": {"reason": "impl_failed"}}
    assert _has_terminal_sentinel(base) is True

    base.last_result = {"paused_status": "silently_idle"}
    assert _has_terminal_sentinel(base) is False

    base.last_result = {"paused_status": "needs_salvage"}
    assert _has_terminal_sentinel(base) is False

    base.last_result = None
    assert _has_terminal_sentinel(base) is False

    base.last_result = "not-a-dict"  # type: ignore[assignment]
    assert _has_terminal_sentinel(base) is False


def _staged_session(
    last_result: dict[str, object] | None,
    source: LastResultSource | None = LastResultSource.EMIT_CLI,
) -> Session:
    sess = Session(
        id="staged-pred",
        name="client-a/staged-pred",
        client="client-a",
        purpose=SessionPurpose.IMPL,
        status=SessionStatus.ACTIVE,
        workspace_path=Path("/tmp/ws"),
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    sess.last_result = last_result
    sess.last_result_source = source
    return sess


class TestHoldsStagedEmitResultIncludeConsumed:
    """#3152: ``include_consumed`` widens only the consumed check."""

    def test_unconsumed_staged_result_holds_under_both_shapes(self) -> None:
        sess = _staged_session({"status": "shipped"})
        assert holds_staged_emit_result(sess) is True
        assert holds_staged_emit_result(sess, include_consumed=True) is True

    def test_consumed_result_holds_only_with_include_consumed(self) -> None:
        sess = _staged_session({"status": "shipped"})
        _stamp_sentinel_partial_route_consumed(sess)
        assert holds_staged_emit_result(sess) is False
        assert holds_staged_emit_result(sess, include_consumed=True) is True

    @pytest.mark.parametrize(
        ("last_result", "source"),
        [
            pytest.param(
                {"status": "shipped"},
                LastResultSource.STOP_HOOK_HARVEST,
                id="non-emit-cli",
            ),
            pytest.param(
                {"paused_status": "silently_idle"},
                LastResultSource.EMIT_CLI,
                id="parked-marker",
            ),
            pytest.param(None, LastResultSource.EMIT_CLI, id="no-result"),
        ],
    )
    def test_never_holds_without_staged_terminal_emit(
        self,
        last_result: dict[str, object] | None,
        source: LastResultSource,
    ) -> None:
        sess = _staged_session(last_result, source)
        assert holds_staged_emit_result(sess) is False
        assert holds_staged_emit_result(sess, include_consumed=True) is False


def test_awaiting_subagent_and_window_constant_removed_from_reconcile() -> None:
    """#1969: _awaiting_subagent and its window constant no longer exist on
    cw.reconcile's import/__all__ surface. liveness.py's distress check now
    reads the agent_spawn_stamp counter directly via
    _read_unresolved_subagent_spawn (the sibling call site #1947 already
    migrated in phantom/_detect.py) instead of inferring subagent liveness
    from transcript tool_use/tool_result pairing.
    """
    import cw.reconcile as reconcile_pkg

    assert not hasattr(reconcile_pkg, "_awaiting_subagent")
    assert "_awaiting_subagent" not in reconcile_pkg.__all__
    assert not hasattr(reconcile_pkg, "SUBAGENT_LIVENESS_WINDOW_SECONDS")
    assert "SUBAGENT_LIVENESS_WINDOW_SECONDS" not in reconcile_pkg.__all__


# ---------------------------------------------------------------------------
# Task A2: watchdog skips workers awaiting a subagent
# ---------------------------------------------------------------------------


def test_detect_usage_limit_returns_true_when_message_present(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """_detect_usage_limit returns True for a usage-limit phrase (#486)."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-ul-direct"
    sess = _mk_headless_daemon_session("ul-direct", worktree, started_at)

    transcript = _write_idle_transcript_with_text(
        home, worktree, "You've hit your session limit · resets 5:20pm"
    )
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    detection = _detect_usage_limit(sess)
    assert detection.detected is True
    # No top-level "timestamp" on the record → no anchors available.
    assert detection.matched_at is None
    assert detection.transcript_tail_at is None


def test_detect_usage_limit_true_for_non_hit_variant(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """_detect_usage_limit recognises a wording without "hit" (#2220)."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-ul-non-hit"
    sess = _mk_headless_daemon_session("ul-non-hit", worktree, started_at)

    transcript = _write_idle_transcript_with_text(
        home, worktree, "usage limit; resets 5:20pm, too far out to wait for"
    )
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    detection = _detect_usage_limit(sess)
    assert detection.detected is True


def test_detect_usage_limit_returns_false_when_absent(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """_detect_usage_limit returns False for a normal assistant message (#486)."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-no-ul"
    sess = _mk_headless_daemon_session("no-ul", worktree, started_at)

    transcript = _write_idle_transcript_with_text(
        home, worktree, "Here is my analysis of the task."
    )
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    assert _detect_usage_limit(sess).detected is False


def test_detect_usage_limit_returns_false_for_stale_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """_detect_usage_limit returns False when transcript predates started_at (#486)."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)  # session started at 01:00
    worktree = tmp_path / "wt-stale-ul"
    sess = _mk_headless_daemon_session("stale-ul", worktree, started_at)

    transcript = _write_idle_transcript_with_text(
        home, worktree, "You've hit your session limit · resets 5:20pm"
    )
    # Stamp BEFORE started_at so the stale-transcript guard fires.
    before_ts = started_at.timestamp() - 3600
    os.utime(str(transcript), (before_ts, before_ts))

    detection = _detect_usage_limit(sess)
    assert detection.detected is False
    assert detection.matched_at is None
    assert detection.transcript_tail_at is None


def test_detect_usage_limit_returns_false_when_no_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """_detect_usage_limit returns False when no transcript exists (#486)."""
    from cw.reconcile import _detect_usage_limit

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-no-trans"
    sess = _mk_headless_daemon_session("no-trans", worktree, started_at)
    # Do NOT write any transcript — project dir doesn't exist either.

    detection = _detect_usage_limit(sess)
    assert detection.detected is False
    assert detection.matched_at is None
    assert detection.transcript_tail_at is None


# ---------------------------------------------------------------------------
# #1482: dangling (unresolved, non-subagent) tool_use detection
# ---------------------------------------------------------------------------


def _tool_use_record(
    tool_id: str, name: str, *, input_: dict[str, object] | None = None
) -> dict[str, object]:
    """One assistant tool_use record for _write_transcript_records (#1482)."""
    block: dict[str, object] = {"type": "tool_use", "id": tool_id, "name": name}
    if input_ is not None:
        block["input"] = input_
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [block]},
    }


def _tool_result_record(tool_use_id: str) -> dict[str, object]:
    """One user tool_result record for _write_transcript_records (#1482)."""
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id}]},
    }


def test_detect_dangling_tool_use_returns_evidence_for_unresolved_bash_call(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """An unresolved Bash tool_use at the transcript tail returns its evidence
    (#1482)."""
    from cw.reconcile._shared import DanglingToolUseEvidence, _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-bash"
    sess = _mk_headless_daemon_session("dangling-bash", worktree, started_at)

    command = "prep_pr_finalize.py verify --require-automerge"
    transcript = _write_transcript_records(
        home, worktree, [_tool_use_record("tu1", "Bash", input_={"command": command})]
    )
    _stamp_after_start(transcript, started_at)

    evidence = _detect_dangling_tool_use(sess)
    assert evidence == DanglingToolUseEvidence(
        tool_name="Bash", command_snippet=command
    )


def test_detect_dangling_tool_use_returns_none_when_resolved(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A resolved tool_use/tool_result pair returns None (#1482)."""
    from cw.reconcile._shared import _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-resolved"
    sess = _mk_headless_daemon_session("dangling-resolved", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _tool_use_record("tu1", "Bash", input_={"command": "ls"}),
            _tool_result_record("tu1"),
        ],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_dangling_tool_use(sess) is None


def test_detect_dangling_tool_use_returns_latest_unresolved_among_multiple_pairs(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Several resolved pairs plus one trailing unresolved call returns the
    trailing one, not an earlier resolved one (#1482)."""
    from cw.reconcile._shared import DanglingToolUseEvidence, _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-multi"
    sess = _mk_headless_daemon_session("dangling-multi", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _tool_use_record("tu1", "Read", input_={"file_path": "/a"}),
            _tool_result_record("tu1"),
            _tool_use_record("tu2", "Write", input_={"file_path": "/b"}),
            _tool_result_record("tu2"),
            _tool_use_record("tu3", "Bash", input_={"command": "pytest"}),
        ],
    )
    _stamp_after_start(transcript, started_at)

    evidence = _detect_dangling_tool_use(sess)
    assert evidence == DanglingToolUseEvidence(
        tool_name="Bash", command_snippet="pytest"
    )


def test_detect_dangling_tool_use_truncates_long_command(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A command longer than the snippet cap is truncated with a trailing
    ellipsis (#1482)."""
    from cw.reconcile._shared import (
        _TOOL_USE_COMMAND_SNIPPET_MAX_CHARS,
        _detect_dangling_tool_use,
    )

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-long"
    sess = _mk_headless_daemon_session("dangling-long", worktree, started_at)

    command = "x" * (_TOOL_USE_COMMAND_SNIPPET_MAX_CHARS + 50)
    transcript = _write_transcript_records(
        home, worktree, [_tool_use_record("tu1", "Bash", input_={"command": command})]
    )
    _stamp_after_start(transcript, started_at)

    evidence = _detect_dangling_tool_use(sess)
    assert evidence is not None
    assert evidence.command_snippet is not None
    assert len(evidence.command_snippet) == _TOOL_USE_COMMAND_SNIPPET_MAX_CHARS + 1
    assert evidence.command_snippet.endswith("…")
    assert evidence.command_snippet.startswith(
        "x" * _TOOL_USE_COMMAND_SNIPPET_MAX_CHARS
    )


def test_detect_dangling_tool_use_returns_none_for_missing_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No locatable transcript → None (fail-open, mirrors _detect_usage_limit)
    (#1482)."""
    from cw.reconcile._shared import _detect_dangling_tool_use

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-notrans"
    sess = _mk_headless_daemon_session("dangling-notrans", worktree, started_at)

    assert _detect_dangling_tool_use(sess) is None


def test_detect_dangling_tool_use_returns_none_on_malformed_json_lines(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Malformed JSONL lines are skipped without raising; a correct resolved
    pair around them still returns None (#1482)."""
    from cw.reconcile._shared import _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-malformed"
    sess = _mk_headless_daemon_session("dangling-malformed", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _tool_use_record("tu1", "Bash", input_={"command": "ls"}),
            _tool_result_record("tu1"),
        ],
    )
    with transcript.open("a") as handle:
        handle.write("{not valid json\n")
    _stamp_after_start(transcript, started_at)

    assert _detect_dangling_tool_use(sess) is None


def test_detect_dangling_tool_use_ignores_agent_and_task_tool_names(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1969 regression pin: a dangling Agent tool_use AND a dangling Task
    tool_use are both excluded -- that domain belongs exclusively to
    _unresolved_subagent_spawn_age_seconds/agent_spawn_stamp, since
    PostToolUse:Agent fires at launch-return rather than subagent completion,
    which would false-fire this detector against a still-outstanding
    subagent spawn (#1482)."""
    from cw.reconcile._shared import _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-agent"
    sess = _mk_headless_daemon_session("dangling-agent", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _tool_use_record("tu1", "Agent"),
            _tool_use_record("tu2", "Task"),
        ],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_dangling_tool_use(sess) is None


def test_apply_tool_use_block_tracks_subagent_spawns_only_when_asked() -> None:
    """#4636: queue peek opts in to Agent/Task calls; the default skips them."""
    from cw.reconcile._shared._detectors import _apply_tool_use_block

    block: dict[str, object] = {"type": "tool_use", "id": "tu1", "name": "Agent"}
    default: dict[str, tuple[str, dict[str, object]]] = {}
    opted_in: dict[str, tuple[str, dict[str, object]]] = {}

    _apply_tool_use_block(default, block)
    _apply_tool_use_block(opted_in, block, include_subagent_spawns=True)

    assert default == {}
    assert opted_in == {"tu1": ("Agent", block)}


def test_detect_dangling_tool_use_handles_tool_without_command_input(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A non-Bash tool with no input.command still returns evidence, with
    command_snippet=None (#1482)."""
    from cw.reconcile._shared import DanglingToolUseEvidence, _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-nocommand"
    sess = _mk_headless_daemon_session("dangling-nocommand", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [_tool_use_record("tu1", "Write", input_={"file_path": "/a", "content": "x"})],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_dangling_tool_use(sess) == DanglingToolUseEvidence(
        tool_name="Write", command_snippet=None
    )


def test_dangling_tool_use_detector_importable_from_reconcile_package() -> None:
    """Pins the re-export surface (#1482), mirrors
    test_awaiting_subagent_and_window_constant_removed_from_reconcile's style
    but as a positive-presence check."""
    from cw.reconcile import (
        _DANGLING_TOOL_USE_REASON,
        DanglingToolUseEvidence,
        _detect_dangling_tool_use,
    )

    assert _DANGLING_TOOL_USE_REASON == "dangling_tool_use"
    assert callable(_detect_dangling_tool_use)
    assert DanglingToolUseEvidence is not None


def test_bash_command_snippet_redacts_secret_shaped_substrings(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A command containing a token=/Authorization:/ghp_-shaped substring has
    the secret replaced with executor_diagnostics.redact()'s placeholder
    before truncation (#1482 R2 pre-flight resolution, operator comment
    2026-09-05T12:42:16Z)."""
    from cw.reconcile._shared import _detect_dangling_tool_use

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-dangling-secret"
    sess = _mk_headless_daemon_session("dangling-secret", worktree, started_at)

    secret = "c" * 40
    command = f"curl -H 'Authorization: {secret}' https://example.com"
    transcript = _write_transcript_records(
        home, worktree, [_tool_use_record("tu1", "Bash", input_={"command": command})]
    )
    _stamp_after_start(transcript, started_at)

    evidence = _detect_dangling_tool_use(sess)
    assert evidence is not None
    assert evidence.command_snippet is not None
    assert secret not in evidence.command_snippet
    assert "<redacted>" in evidence.command_snippet


# ---------------------------------------------------------------------------
# #2251: unconsumed queue-operation enqueue notification at the transcript tail
# ---------------------------------------------------------------------------

_BG_DONE_TEXT = "Background command ci-local.sh completed (exit code 0)"


def _unconsumed_queue_session(
    tmp_path: Path, name: str
) -> tuple[Session, Path, Path, datetime]:
    """Return ``(session, home, worktree, started_at)`` for the #2251 tests."""
    home = Path.home()
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / f"wt-{name}"
    sess = _mk_headless_daemon_session(name, worktree, started_at)
    return sess, home, worktree, started_at


def test_detect_unconsumed_queue_notification_returns_text_for_trailing_enqueue(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A transcript whose last record is a queue-operation enqueue returns that
    record's content (#2251)."""
    from cw.reconcile._shared import _detect_unconsumed_queue_notification

    sess, home, worktree, started_at = _unconsumed_queue_session(
        tmp_path, "uqn-trailing"
    )
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _tool_use_record("tu1", "Bash", input_={"command": "ci-local.sh"}),
            _tool_result_record("tu1"),
            _notification_record(_BG_DONE_TEXT, kind="queue-operation"),
        ],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_unconsumed_queue_notification(sess) == _BG_DONE_TEXT


def test_detect_unconsumed_queue_notification_returns_none_when_not_last_record(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """An enqueue record followed by a later assistant turn means the session
    resumed and consumed it → None (#2251)."""
    from cw.reconcile._shared import _detect_unconsumed_queue_notification

    sess, home, worktree, started_at = _unconsumed_queue_session(
        tmp_path, "uqn-consumed"
    )
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _notification_record(_BG_DONE_TEXT, kind="queue-operation"),
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "gate passed"}],
                },
            },
        ],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_unconsumed_queue_notification(sess) is None


def test_detect_unconsumed_queue_notification_returns_none_for_dequeue_operation(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Only ``operation == "enqueue"`` counts; a trailing dequeue-shaped
    queue-operation record returns None (#2251)."""
    from cw.reconcile._shared import (
        _QUEUE_OPERATION_RECORD_TYPE,
        _detect_unconsumed_queue_notification,
    )

    sess, home, worktree, started_at = _unconsumed_queue_session(
        tmp_path, "uqn-dequeue"
    )
    transcript = _write_transcript_records(
        home, worktree, [{"type": _QUEUE_OPERATION_RECORD_TYPE, "op": "dequeue"}]
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_unconsumed_queue_notification(sess) is None


def test_detect_unconsumed_queue_notification_returns_none_for_missing_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No locatable transcript → None (fail-open, mirrors
    _detect_dangling_tool_use) (#2251)."""
    from cw.reconcile._shared import _detect_unconsumed_queue_notification

    sess, _home, _worktree, _started_at = _unconsumed_queue_session(
        tmp_path, "uqn-notrans"
    )

    assert _detect_unconsumed_queue_notification(sess) is None


def test_detect_unconsumed_queue_notification_returns_none_on_read_error(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A located-but-unreadable transcript (OSError on open) → None, same
    injection technique as the widened-timestamp OSError test (#2251)."""
    from cw.reconcile._shared import _detect_unconsumed_queue_notification

    sess, _home, worktree, _started_at = _unconsumed_queue_session(
        tmp_path, "uqn-oserror"
    )
    fake_path = worktree / "does-not-exist.jsonl"
    monkeypatch.setattr(
        "cw.reconcile._shared._detectors._locate_session_transcript",
        lambda *_a, **_kw: fake_path,
    )

    assert _detect_unconsumed_queue_notification(sess) is None


def test_detect_unconsumed_queue_notification_returns_none_on_malformed_json_lines(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Malformed and non-dict JSONL lines are skipped without raising; the last
    *well-formed* record decides. A trailing garbage line after a consumed
    enqueue still returns None, and one after an unconsumed enqueue still
    returns its text (#2251)."""
    from cw.reconcile._shared import _detect_unconsumed_queue_notification

    sess, home, worktree, started_at = _unconsumed_queue_session(
        tmp_path, "uqn-malformed"
    )
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _notification_record(_BG_DONE_TEXT, kind="queue-operation"),
            _tool_result_record("tu1"),
        ],
    )
    with transcript.open("a") as handle:
        handle.write("{not valid json\n")
        handle.write("[1, 2]\n")
    _stamp_after_start(transcript, started_at)

    assert _detect_unconsumed_queue_notification(sess) is None

    transcript.write_text(
        json.dumps(_notification_record(_BG_DONE_TEXT, kind="queue-operation"))
        + "\n{not valid json\n"
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_unconsumed_queue_notification(sess) == _BG_DONE_TEXT


def test_detect_unconsumed_queue_notification_returns_none_for_non_string_content(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A trailing enqueue record whose content is not a string returns None
    (#2251)."""
    from cw.reconcile._shared import (
        _QUEUE_OPERATION_ENQUEUE,
        _QUEUE_OPERATION_RECORD_TYPE,
        _detect_unconsumed_queue_notification,
    )

    sess, home, worktree, started_at = _unconsumed_queue_session(tmp_path, "uqn-nonstr")
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            {
                "type": _QUEUE_OPERATION_RECORD_TYPE,
                "operation": _QUEUE_OPERATION_ENQUEUE,
                "content": ["x"],
            }
        ],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_unconsumed_queue_notification(sess) is None


def test_detect_unconsumed_queue_notification_truncates_and_redacts_long_content(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """The notification text is redacted, then capped at the shared snippet
    length with a trailing ellipsis (#2251)."""
    from cw.reconcile._shared import (
        _TOOL_USE_COMMAND_SNIPPET_MAX_CHARS,
        _detect_unconsumed_queue_notification,
    )

    sess, home, worktree, started_at = _unconsumed_queue_session(tmp_path, "uqn-long")
    secret = "c" * 40
    content = f"Authorization: {secret} " + "y" * (
        _TOOL_USE_COMMAND_SNIPPET_MAX_CHARS + 50
    )
    transcript = _write_transcript_records(
        home, worktree, [_notification_record(content, kind="queue-operation")]
    )
    _stamp_after_start(transcript, started_at)

    snippet = _detect_unconsumed_queue_notification(sess)
    assert snippet is not None
    assert secret not in snippet
    assert "<redacted>" in snippet
    assert len(snippet) == _TOOL_USE_COMMAND_SNIPPET_MAX_CHARS + 1
    assert snippet.endswith("…")


def test_unconsumed_queue_notification_reason_importable_from_reconcile_package() -> (
    None
):
    """Pins the re-export surface (#2251), mirrors
    test_dangling_tool_use_detector_importable_from_reconcile_package."""
    from cw.reconcile import (
        _UNCONSUMED_QUEUE_NOTIFICATION_REASON,
        _detect_unconsumed_queue_notification,
    )

    assert _UNCONSUMED_QUEUE_NOTIFICATION_REASON == "unconsumed_queue_notification"
    assert callable(_detect_unconsumed_queue_notification)


# ---------------------------------------------------------------------------
# #1345: usage-limit recency bound — matched_at / transcript_tail_at tracking
# ---------------------------------------------------------------------------

_UL_TEXT = "You've hit your session limit · resets 5:20pm"


def _stamp_after_start(transcript: Path, started_at: datetime) -> None:
    """Stamp mtime after started_at so the stale-transcript guard doesn't fire."""
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))


def test_detect_usage_limit_matched_at_is_last_matching_record_timestamp(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """matched_at is the LAST matching record's timestamp (last-match-wins)."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-lastmatch"
    sess = _mk_headless_daemon_session("lastmatch", worktree, started_at)

    t0 = "2026-01-01T00:00:10+00:00"
    t1 = "2026-01-01T00:00:20+00:00"
    t2 = "2026-01-01T00:00:30+00:00"
    t3 = "2026-01-01T00:00:40+00:00"
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record(_UL_TEXT, t0),
            _ul_record("continuing work", t1),
            _ul_record("You've hit your usage limit again", t2),
            _ul_record("all done", t3),
        ],
    )
    _stamp_after_start(transcript, started_at)

    detection = _detect_usage_limit(sess)
    assert detection.detected is True
    assert detection.matched_at == datetime.fromisoformat(t2)
    assert detection.transcript_tail_at == datetime.fromisoformat(t3)


def test_detect_usage_limit_matched_text_is_last_matching_record_text(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """matched_text carries the LAST matching record's text, even untimestamped
    (#2324: feeds parse_usage_limit_reset without a second transcript scan).

    matched_at is that same record's OWN timestamp: an untimestamped latest
    match leaves it None rather than borrowing an older match's timestamp,
    which would fake a zero gap to the recency gate (#2324 review round 2).
    """
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-matched-text"
    sess = _mk_headless_daemon_session("matched-text", worktree, started_at)

    last_text = "You've hit your weekly limit · resets Sep 26, 11pm"
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record(_UL_TEXT, "2026-01-01T00:00:10+00:00"),
            _ul_record("continuing work", "2026-01-01T00:00:20+00:00"),
            _ul_record(last_text),
        ],
    )
    _stamp_after_start(transcript, started_at)

    detection = _detect_usage_limit(sess)
    assert detection.detected is True
    assert detection.matched_text == last_text
    assert detection.matched_at is None


def test_detect_usage_limit_matched_text_none_when_nothing_matched(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No usage-limit match leaves matched_text at its None default (#2324)."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-matched-none"
    sess = _mk_headless_daemon_session("matched-none", worktree, started_at)
    transcript = _write_transcript_records(
        home, worktree, [_ul_record("all fine", "2026-01-01T00:00:10+00:00")]
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_usage_limit(sess).matched_text is None


def test_detect_usage_limit_transcript_tail_at_tracks_last_record_even_when_unmatched(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """transcript_tail_at follows the last content record even if it's unmatched."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-tailunmatched"
    sess = _mk_headless_daemon_session("tailunmatched", worktree, started_at)

    t0 = "2026-01-01T00:00:10+00:00"
    t1 = "2026-01-01T00:10:00+00:00"
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record(_UL_TEXT, t0),
            _ul_record("later unrelated work", t1),
        ],
    )
    _stamp_after_start(transcript, started_at)

    detection = _detect_usage_limit(sess)
    assert detection.detected is True
    assert detection.matched_at == datetime.fromisoformat(t0)
    assert detection.transcript_tail_at == datetime.fromisoformat(t1)


def test_detect_usage_limit_matched_at_none_when_matching_record_has_no_timestamp(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A matching record without a parseable timestamp yields matched_at None."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-matchnots"
    sess = _mk_headless_daemon_session("matchnots", worktree, started_at)

    t1 = "2026-01-01T00:00:20+00:00"
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record(_UL_TEXT, None),
            _ul_record("done", t1),
        ],
    )
    _stamp_after_start(transcript, started_at)

    detection = _detect_usage_limit(sess)
    assert detection.detected is True
    assert detection.matched_at is None
    # The later non-matching record still carries a parseable tail timestamp.
    assert detection.transcript_tail_at == datetime.fromisoformat(t1)


def test_detect_usage_limit_tail_none_when_no_record_has_timestamp(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No record carries a parseable timestamp → transcript_tail_at is None."""
    from cw.reconcile import _detect_usage_limit

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-nots"
    sess = _mk_headless_daemon_session("nots", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record(_UL_TEXT, None),
            _ul_record("done", None),
        ],
    )
    _stamp_after_start(transcript, started_at)

    detection = _detect_usage_limit(sess)
    assert detection.detected is True
    assert detection.matched_at is None
    assert detection.transcript_tail_at is None


# ---------------------------------------------------------------------------
# #1923: provider-overload (API 529) diagnostic scanner — _detect_provider_overload
# ---------------------------------------------------------------------------


def test_detect_provider_overload_returns_true_for_queue_operation_record(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A queue-operation-typed record carrying the captured 529 text → True."""
    from cw.reconcile import _detect_provider_overload

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-qo"
    sess = _mk_headless_daemon_session("po-qo", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [_notification_record(PROVIDER_OVERLOAD_TEXT, kind="queue-operation")],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_provider_overload(sess) is True


def test_detect_provider_overload_returns_true_for_user_record(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A user-typed record carrying the captured 529 text → True."""
    from cw.reconcile import _detect_provider_overload

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-user"
    sess = _mk_headless_daemon_session("po-user", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [_notification_record(PROVIDER_OVERLOAD_TEXT, kind="user")],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_provider_overload(sess) is True


def test_detect_provider_overload_returns_false_when_absent(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No matching text anywhere in the transcript → False."""
    from cw.reconcile import _detect_provider_overload

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-absent"
    sess = _mk_headless_daemon_session("po-absent", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [_notification_record("routine progress update", kind="user")],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_provider_overload(sess) is False


def test_detect_provider_overload_returns_false_when_no_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No locatable transcript → False (mirrors _detect_usage_limit's fail-open)."""
    from cw.reconcile import _detect_provider_overload

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-notrans"
    sess = _mk_headless_daemon_session("po-notrans", worktree, started_at)

    assert _detect_provider_overload(sess) is False


def test_detect_provider_overload_ignores_assistant_typed_record(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Regression: an assistant-typed, list-content record carrying the same

    text must NOT be picked up -- proves this scanner does not accidentally
    piggyback on _iter_assistant_records (#1923).
    """
    from cw.reconcile import _detect_provider_overload

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-assistant"
    sess = _mk_headless_daemon_session("po-assistant", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [_ul_record(PROVIDER_OVERLOAD_TEXT)],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_provider_overload(sess) is False


def test_detect_provider_overload_is_case_sensitive(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A lowercased variant of the signature must NOT match."""
    from cw.reconcile import _detect_provider_overload

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-case"
    sess = _mk_headless_daemon_session("po-case", worktree, started_at)

    transcript = _write_transcript_records(
        home,
        worktree,
        [_notification_record("api error: 529 overloaded", kind="user")],
    )
    _stamp_after_start(transcript, started_at)

    assert _detect_provider_overload(sess) is False


# ---------------------------------------------------------------------------
# #1345: usage-limit recency bound — _usage_limit_is_recent contract
# ---------------------------------------------------------------------------


def test_usage_limit_is_recent_false_when_not_detected() -> None:
    """Not detected → always False, regardless of window."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    detection = UsageLimitDetection(
        detected=False, matched_at=None, transcript_tail_at=None
    )
    assert _usage_limit_is_recent(detection, window_seconds=300) is False


def test_usage_limit_is_recent_true_when_match_at_tail() -> None:
    """Match landing at the transcript tail (gap 0) is recent."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    ts = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    detection = UsageLimitDetection(detected=True, matched_at=ts, transcript_tail_at=ts)
    assert _usage_limit_is_recent(detection, window_seconds=300) is True


def test_usage_limit_is_recent_false_when_gap_exceeds_window() -> None:
    """A limit message far before the tail is stale (early+unrelated scenario)."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    matched = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    tail = matched + timedelta(seconds=301)
    detection = UsageLimitDetection(
        detected=True, matched_at=matched, transcript_tail_at=tail
    )
    assert _usage_limit_is_recent(detection, window_seconds=300) is False


def test_usage_limit_is_recent_boundary_gap_equals_window_is_recent() -> None:
    """Gap exactly equal to the window is recent (<= boundary)."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    matched = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    tail = matched + timedelta(seconds=300)
    detection = UsageLimitDetection(
        detected=True, matched_at=matched, transcript_tail_at=tail
    )
    assert _usage_limit_is_recent(detection, window_seconds=300) is True


def test_usage_limit_is_recent_fails_open_when_timestamps_missing_default() -> None:
    """Detected but no anchor → returns fail_open (default True)."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    detection = UsageLimitDetection(
        detected=True, matched_at=None, transcript_tail_at=None
    )
    assert _usage_limit_is_recent(detection, window_seconds=300) is True


def test_usage_limit_is_recent_fails_closed_when_missing_and_no_fail_open() -> None:
    """Detected but no anchor with fail_open=False → returns False."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    detection = UsageLimitDetection(
        detected=True, matched_at=None, transcript_tail_at=datetime.now(UTC)
    )
    assert (
        _usage_limit_is_recent(detection, window_seconds=60, fail_open=False) is False
    )


def test_usage_limit_is_recent_fails_closed_on_incomplete_scan() -> None:
    """A matching record in an incomplete transcript is not positive evidence."""
    from cw.reconcile._shared import UsageLimitDetection, _usage_limit_is_recent

    ts = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    detection = UsageLimitDetection(
        detected=True,
        matched_at=ts,
        transcript_tail_at=ts,
        transcript_scan_complete=False,
    )
    assert _usage_limit_is_recent(detection, window_seconds=300) is False


def test_iter_assistant_records_skips_malformed_and_parses_valid(
    tmp_path: Path,
) -> None:
    """_iter_assistant_records skips every non-conforming record shape and a
    malformed timestamp, yielding only well-formed assistant records."""
    from cw.reconcile._shared import _iter_assistant_records

    path = tmp_path / "mixed.jsonl"
    lines = [
        "{not valid json",  # JSONDecodeError → skip
        json.dumps([1, 2, 3]),  # non-dict record → skip
        json.dumps({"type": "user", "message": {"role": "user"}}),  # not assistant
        json.dumps({"type": "assistant", "message": "oops"}),  # message not dict
        json.dumps(
            {"type": "assistant", "message": {"role": "assistant", "content": "x"}}
        ),  # content not list → skip
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "not-a-timestamp",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "bad ts"}],
                },
            }
        ),  # malformed timestamp → ts None, still yielded
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-01-01T00:00:05+00:00",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "good"}],
                },
            }
        ),
    ]
    path.write_text("\n".join(lines) + "\n")

    results = list(_iter_assistant_records(path))

    assert results == [
        (None, "bad ts"),
        (datetime(2026, 1, 1, 0, 0, 5, tzinfo=UTC), "good"),
    ]


def test_iter_assistant_records_returns_empty_on_missing_file(
    tmp_path: Path,
) -> None:
    """A missing transcript file (OSError on open) yields nothing."""
    from cw.reconcile._shared import _iter_assistant_records

    assert list(_iter_assistant_records(tmp_path / "does-not-exist.jsonl")) == []


def test_reconcile_tolerates_malformed_json_from_claude_agents(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """json.JSONDecodeError from _claude_agents_json → daemon_errored semantics.

    reconcile() must NOT raise; with live ACTIVE sessions present the outage
    guard fires and state is left unchanged (#432).
    """
    state = CwState(
        sessions=[
            _mk_session("s-json", "ref-json"),
        ]
    )
    save_state(state)

    def _bad_json() -> list[dict[str, object]]:
        msg = "bad json"
        raise json.JSONDecodeError(msg, "", 0)

    monkeypatch.setattr("cw.reconcile.core._claude_agents_json", _bad_json)

    # Must not raise
    report = reconcile()

    assert report.phantom_session_ids == []
    # State must be unchanged — no session reaped
    reloaded = load_state()
    s = reloaded.find_by_name_or_id("s-json")
    assert s is not None
    assert s.status == SessionStatus.ACTIVE


def test_reconcile_tolerates_file_not_found_from_claude_agents(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FileNotFoundError (claude not on PATH) → daemon_errored semantics.

    reconcile() must NOT raise; with live ACTIVE sessions present the outage
    guard fires and state is left unchanged (#432).
    """
    state = CwState(
        sessions=[
            _mk_session("s-fnf", "ref-fnf"),
        ]
    )
    save_state(state)

    def _no_binary() -> list[dict[str, object]]:
        msg = "No such file or directory: 'claude'"
        raise FileNotFoundError(msg)

    monkeypatch.setattr("cw.reconcile.core._claude_agents_json", _no_binary)

    # Must not raise
    report = reconcile()

    assert report.phantom_session_ids == []
    # State must be unchanged — no session reaped
    reloaded = load_state()
    s = reloaded.find_by_name_or_id("s-fnf")
    assert s is not None
    assert s.status == SessionStatus.ACTIVE


def test_reconcile_tolerates_timeout_from_claude_agents(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """subprocess.TimeoutExpired from _claude_agents_json → daemon_errored semantics.

    A `claude agents --json` hang must not wedge sessions_lock or trigger
    mass-reaping. reconcile() must NOT raise; with live ACTIVE sessions
    present the outage guard fires and state is left unchanged (#1230).
    """
    state = CwState(
        sessions=[
            _mk_session("s-timeout", "ref-timeout"),
        ]
    )
    save_state(state)

    def _hangs() -> list[dict[str, object]]:
        raise subprocess.TimeoutExpired(
            cmd=["claude", "agents", "--json"], timeout=CLAUDE_AGENTS_TIMEOUT_SECONDS
        )

    monkeypatch.setattr("cw.reconcile.core._claude_agents_json", _hangs)

    # Must not raise
    report = reconcile()

    assert report.phantom_session_ids == []
    # State must be unchanged — no session reaped, no reap/park mutation
    reloaded = load_state()
    s = reloaded.find_by_name_or_id("s-timeout")
    assert s is not None
    assert s.status == SessionStatus.ACTIVE


# ---------------------------------------------------------------------------
# GitHub issue #431: salvage all terminal-no-retry statuses + skip parked sessions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        "scope_exceeded",
        "forbidden_area",
        "merge_gate_blocked",
    ],
)
def test_salvage_all_terminal_statuses_from_phantom(
    status: str,
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom session whose transcript emits each non-retry terminal status must be
    salvaged and routed to BLOCKED_ON_USER, NOT reverted to PENDING and NOT
    silently marked COMPLETED (#431, #1566).

    Covers the bug where _SALVAGE_TERMINAL_STATUSES was {"shipped", "no_op"} and
    missed scope_exceeded, forbidden_area, plan_pending_approval,
    review_pending_approval, merge_gate_blocked, and the PAUSED_FOR_USER_INPUT
    statuses. scope_exceeded/forbidden_area/merge_gate_blocked additionally must
    NOT be marked COMPLETED (#1566): live dispatch routes them to
    BLOCKED_ON_USER, so salvage must agree.
    """
    home = Path.home()

    ticket_id = f"431-{status}"
    worktree = tmp_path / f"wt-{status}"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    # Past the spawn grace window but well under headless budget (phantom path).
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        ticket_id, worktree, started_at, surface_ref="gone-ref"
    )
    payload = _make_terminal_payload(status, ticket_id)
    _write_salvage_transcript(
        home, worktree, f"uuid-{status}", payload, surface_ref="gone-ref"
    )

    alive = _mk_session("alive-431", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=ticket_id,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        report = reconcile()

    assert ticket_id not in report.reverted_ticket_ids, (
        f"status={status!r}: ticket must NOT be reverted to PENDING (salvaged terminal)"
    )
    reloaded = next(s for s in load_state().sessions if s.id == ticket_id)
    assert reloaded.status == SessionStatus.COMPLETED, (
        f"status={status!r}: session must be COMPLETED after salvage"
    )
    assert reloaded.completed_reason == CompletionReason.NORMAL
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
    assert task.status == QueueItemStatus.BLOCKED_ON_USER, (
        f"status={status!r}: queue task must be BLOCKED_ON_USER, not "
        "silently marked COMPLETED (#1566)"
    )


@pytest.mark.parametrize(
    "status",
    [
        "ambiguities_pending_resolution",
        "premises_pending_verification",
        "plan_pending_approval",
        "review_pending_approval",
    ],
)
def test_salvage_paused_statuses_from_phantom_route_to_blocked_on_user(
    status: str,
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom session whose transcript emits a paused status must be salvaged and
    the queue task must be set to BLOCKED_ON_USER (not COMPLETED), so downstream
    operators know the session requires human input before re-dispatch (#471).
    """
    home = Path.home()

    ticket_id = f"471p-{status}"
    worktree = tmp_path / f"wt-{status}"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    # Past the spawn grace window but well under headless budget (phantom path).
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        ticket_id, worktree, started_at, surface_ref="gone-ref"
    )
    payload = _make_terminal_payload(status, ticket_id)
    _write_salvage_transcript(
        home, worktree, f"uuid-{status}", payload, surface_ref="gone-ref"
    )

    alive = _mk_session("alive-471", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=ticket_id,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        report = reconcile()

    assert ticket_id not in report.reverted_ticket_ids, (
        f"status={status!r}: ticket must NOT be reverted to PENDING (salvaged paused)"
    )
    reloaded = next(s for s in load_state().sessions if s.id == ticket_id)
    assert reloaded.status == SessionStatus.COMPLETED, (
        f"status={status!r}: session must be COMPLETED after salvage"
    )
    assert reloaded.completed_reason == CompletionReason.NORMAL
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
    assert task.status == QueueItemStatus.BLOCKED_ON_USER, (
        f"status={status!r}: queue task must be BLOCKED_ON_USER for paused status"
    )


def test_salvage_merge_pending_from_phantom_routes_to_blocked_on_user(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom session whose transcript emits merge_pending must be salvaged
    to BLOCKED_ON_USER, matching dispatch Rule 3b (#899, #1566). No existing
    coverage exercised this status through the salvage path before #1566."""
    home = Path.home()

    status = "merge_pending"
    ticket_id = "899p-merge_pending"
    worktree = tmp_path / f"wt-{status}"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    # Past the spawn grace window but well under headless budget (phantom path).
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        ticket_id, worktree, started_at, surface_ref="gone-ref"
    )
    payload = _make_terminal_payload(status, ticket_id)
    _write_salvage_transcript(
        home, worktree, f"uuid-{status}", payload, surface_ref="gone-ref"
    )

    alive = _mk_session("alive-899", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=ticket_id,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        report = reconcile()

    assert ticket_id not in report.reverted_ticket_ids, (
        "merge_pending ticket must NOT be reverted to PENDING (salvaged terminal)"
    )
    reloaded = next(s for s in load_state().sessions if s.id == ticket_id)
    assert reloaded.status == SessionStatus.COMPLETED, (
        "session must be COMPLETED after salvage"
    )
    assert reloaded.completed_reason == CompletionReason.NORMAL
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
    assert task.status == QueueItemStatus.BLOCKED_ON_USER, (
        "merge_pending queue task must be BLOCKED_ON_USER, matching dispatch Rule 3b"
    )


def test_salvage_terminal_statuses_constant_is_single_source_of_truth() -> None:
    """Drift guard: _SALVAGE_TERMINAL_STATUSES in reconcile.py must equal
    SALVAGE_TERMINAL_STATUSES from auto_dev_result.py (#431).

    This test exists purely to catch future drift between the two references.
    The implementation makes _SALVAGE_TERMINAL_STATUSES an alias, but this
    assertion ensures no one accidentally re-inlines a narrower set.
    """
    from cw.auto_dev_result import SALVAGE_TERMINAL_STATUSES as _SHARED
    from cw.reconcile import _SALVAGE_TERMINAL_STATUSES as _RECONCILE

    assert _RECONCILE == _SHARED, (
        "_SALVAGE_TERMINAL_STATUSES in reconcile.py drifted from "
        "SALVAGE_TERMINAL_STATUSES in auto_dev_result.py. "
        f"reconcile has {_RECONCILE!r}, shared has {_SHARED!r}"
    )


def test_salvage_dispatch_hold_membership_is_single_source_of_truth() -> None:
    """Drift guard (#1566): queue_status_for_terminal_sentinel's hold set must
    agree with live dispatch's Rule 1/2/5/3b hold-triggering status sets for
    every Status value. Full output equivalence is NOT asserted: Rule 3
    (STAGE_SUCCESS_STATUSES) advances the pipeline stage rather than returning
    a fixed QueueItemStatus -- salvage cannot do that (no live task to
    advance), so only BLOCKED_ON_USER-membership is compared, per R4.
    """
    from typing import get_args

    from cw.auto_dev_result import SALVAGE_HOLD_STATUSES, Status
    from cw.dispatch import routing

    # Dispatch's own bindings, which routing imports but does not re-export.
    dispatch: dict[str, frozenset[str]] = vars(routing)
    dispatch_hold_statuses = (
        dispatch["SCOPE_GATED_APPROVAL_STATUSES"]
        | dispatch["PAUSED_FOR_USER_INPUT_STATUSES"]
        | dispatch["STAGE_FAILURE_STATUSES"]
        | frozenset({"merge_pending"})
    )
    for status in get_args(Status):
        assert (status in SALVAGE_HOLD_STATUSES) == (
            status in dispatch_hold_statuses
        ), f"status={status!r}: salvage classifier vs dispatch Rule 1/2/5/3b diverge"


# Frozen time for backfill tests: session started_at is 60s before frozen now.
_BACKFILL_FROZEN_NOW = "2026-06-01T12:00:00+00:00"
_BACKFILL_STARTED_AT = datetime(2026, 6, 1, 11, 59, 0, tzinfo=UTC)


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_happy_path(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACTIVE DAEMON session matches roster → claude_session_id backfilled."""
    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    worktree = tmp_path / "wt-backfill"
    sess = _mk_headless_daemon_session(
        "backfill-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    assert sess.claude_session_id is None
    save_state(CwState(sessions=[sess]))
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": full_uuid}]
    )
    reconcile()
    # Reload from disk to verify persistence
    reloaded = next(s for s in load_state().sessions if s.id == "backfill-1")
    assert reloaded.claude_session_id == full_uuid


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_no_overwrite(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claude_session_id already set → roster entry does not change it."""
    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    existing = "existing-uuid"
    short_id = full_uuid[:8]
    worktree = tmp_path / "wt-no-overwrite"
    sess = _mk_headless_daemon_session(
        "no-overwrite-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    sess.claude_session_id = existing
    save_state(CwState(sessions=[sess]))
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": full_uuid}]
    )
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "no-overwrite-1")
    assert reloaded.claude_session_id == existing


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_not_in_roster(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """surface_ref absent from roster → claude_session_id stays None."""
    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    worktree = tmp_path / "wt-not-in-roster"
    sess = _mk_headless_daemon_session(
        "not-in-roster-1", worktree, _BACKFILL_STARTED_AT, surface_ref="deadbeef"
    )
    save_state(CwState(sessions=[sess]))
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": full_uuid}]
    )
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "not-in-roster-1")
    assert reloaded.claude_session_id is None


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_outage(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Roster fetch raises → no backfill, no crash; outage guard holds."""
    import subprocess as _subprocess

    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    worktree = tmp_path / "wt-outage"
    sess = _mk_headless_daemon_session(
        "outage-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    save_state(CwState(sessions=[sess]))

    def _raise(*args: object, **kwargs: object) -> None:
        raise _subprocess.CalledProcessError(1, "claude")

    monkeypatch.setattr("cw.reconcile.core._claude_agents_json", _raise)
    # Must not raise
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "outage-1")
    assert reloaded.claude_session_id is None


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_same_tick_liveness(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After backfill, _transcript_recently_active uses the by-id path."""
    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    home = Path.home()

    worktree = tmp_path / "wt-liveness"
    sess = _mk_headless_daemon_session(
        "liveness-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    assert sess.claude_session_id is None
    save_state(CwState(sessions=[sess]))

    # Write the transcript under the full UUID filename (by-id path)
    _write_idle_transcript(home, worktree, filename=f"{full_uuid}.jsonl")

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": full_uuid}]
    )
    reconcile()

    # Session should NOT be flagged silently idle — transcript found via by-id path
    reloaded = next(s for s in load_state().sessions if s.id == "liveness-1")
    assert reloaded.claude_session_id == full_uuid
    # Session still ACTIVE — watchdog did not fire
    assert reloaded.status == SessionStatus.ACTIVE


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_guard_branches(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard branches: only sessions with a matching surface are backfilled."""
    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    worktree = tmp_path / "wt-guard"

    # DAEMON ACTIVE but surface_ref=None
    daemon_no_ref = _mk_headless_daemon_session(
        "guard-no-ref", worktree, _BACKFILL_STARTED_AT, surface_ref=None
    )
    assert daemon_no_ref.claude_session_id is None

    # A matching surface ref is sufficient for backfill.
    user_sess = _mk_session("guard-user", short_id, status=SessionStatus.ACTIVE)

    save_state(CwState(sessions=[daemon_no_ref, user_sess]))
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": full_uuid}]
    )
    reconcile()

    state = load_state()
    reloaded_no_ref = next(s for s in state.sessions if s.id == "guard-no-ref")
    reloaded_user = next(s for s in state.sessions if s.id == "guard-user")
    assert reloaded_no_ref.claude_session_id is None
    assert reloaded_user.claude_session_id == full_uuid


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_malformed_roster(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-str sessionId in roster is skipped; valid entry still backfills."""
    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    worktree = tmp_path / "wt-malformed"
    sess = _mk_headless_daemon_session(
        "malformed-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    save_state(CwState(sessions=[sess]))
    # Roster has a malformed entry alongside the valid one
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": 12345}, {"sessionId": full_uuid}],
    )
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "malformed-1")
    assert reloaded.claude_session_id == full_uuid


# ---------------------------------------------------------------------------
# Transcript-filename fallback tests (GitHub issue #522)
# When cw dev-queue wait drives a long run with no reconcile ticks, the
# session exits claude agents before backfill fires.  The transcript file
# persists, so _csid_from_transcript provides a last-resort resolution.
# ---------------------------------------------------------------------------


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_transcript_fallback(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """surface_ref absent from agents map but transcript exists.

    Resolved via transcript fallback.
    """
    import os

    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]  # "04bf1c48"
    transcript_stem = f"{short_id}-{full_uuid}"
    home = Path.home()
    worktree = tmp_path / "wt-tx-fallback"
    sess = _mk_headless_daemon_session(
        "tx-fallback-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    save_state(CwState(sessions=[sess]))
    # Agents returns a non-matching session (daemon reachable, but our session exited)
    # An empty list would trigger the outage guard and abort reconcile entirely.
    other_uuid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": other_uuid}]
    )
    # Write transcript named <short_id>-<uuid>.jsonl
    tx_path = _write_idle_transcript(
        home, worktree, filename=f"{transcript_stem}.jsonl"
    )
    # Mtime must be after started_at
    after_started = _BACKFILL_STARTED_AT.timestamp() + 1
    os.utime(tx_path, (after_started, after_started))
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "tx-fallback-1")
    assert reloaded.claude_session_id == transcript_stem


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_agents_primary_over_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agents map takes priority over transcript when both are present."""
    import os

    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    transcript_stem = f"{short_id}-different-uuid-xxxx"
    home = Path.home()
    worktree = tmp_path / "wt-agents-primary"
    sess = _mk_headless_daemon_session(
        "agents-primary-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    save_state(CwState(sessions=[sess]))
    # Agents map has the real uuid
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": full_uuid}]
    )
    # Transcript with a different stem — should NOT win
    tx_path = _write_idle_transcript(
        home, worktree, filename=f"{transcript_stem}.jsonl"
    )
    after_started = _BACKFILL_STARTED_AT.timestamp() + 1
    os.utime(tx_path, (after_started, after_started))
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "agents-primary-1")
    # Agents map value wins
    assert reloaded.claude_session_id == full_uuid


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_no_transcript_fallback(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """surface_ref absent from agents map and no transcript → csid stays None."""
    short_id = "04bf1c48"
    home = Path.home()
    worktree = tmp_path / "wt-no-tx"
    sess = _mk_headless_daemon_session(
        "no-tx-fallback-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    save_state(CwState(sessions=[sess]))
    # Non-matching session so outage guard doesn't fire
    other_uuid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": other_uuid}]
    )
    # Manually create the project dir so it exists but is empty
    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True, exist_ok=True)
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "no-tx-fallback-1")
    assert reloaded.claude_session_id is None


@freezegun.freeze_time(_BACKFILL_FROZEN_NOW)
def test_backfill_claude_session_id_stale_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transcript mtime <= started_at (stale reused-worktree) → csid stays None."""
    import os

    full_uuid = "04bf1c48-6b3a-401b-bc3a-0d61b5b7a6ac"
    short_id = full_uuid[:8]
    transcript_stem = f"{short_id}-{full_uuid}"
    home = Path.home()
    worktree = tmp_path / "wt-stale-tx"
    sess = _mk_headless_daemon_session(
        "stale-tx-fallback-1", worktree, _BACKFILL_STARTED_AT, surface_ref=short_id
    )
    save_state(CwState(sessions=[sess]))
    # Non-matching session so outage guard doesn't fire
    other_uuid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json", lambda: [{"sessionId": other_uuid}]
    )
    tx_path = _write_idle_transcript(
        home, worktree, filename=f"{transcript_stem}.jsonl"
    )
    # Mtime exactly == started_at (not strictly after) — stale guard fires
    stale_mtime = _BACKFILL_STARTED_AT.timestamp()
    os.utime(tx_path, (stale_mtime, stale_mtime))
    reconcile()
    reloaded = next(s for s in load_state().sessions if s.id == "stale-tx-fallback-1")
    assert reloaded.claude_session_id is None


# ---------------------------------------------------------------------------
# Dot-encoding regression tests (GitHub issue #463)
# Worktrees under ~/.cw/ contain a dot in the path segment; Claude Code
# encodes BOTH '/' and '.' as '-'.  The old single-replace produced a
# path mismatch that caused all transcript liveness checks to return False,
# letting the idle watchdog falsely reap actively-working sessions.
# ---------------------------------------------------------------------------


def test_claude_project_dir_encodes_dots_as_dashes() -> None:
    """claude_project_dir replaces both '/' and '.' with '-' (Issue #463).

    For a worktree at /home/u/.cw/wt/abc/auto-dev-1 the encoded segment
    must be '-home-u--cw-wt-abc-auto-dev-1' (double dash for '.cw').
    """
    from cw._util import claude_project_dir as _cpd

    result = _cpd("/home/u/.cw/wt/abc/auto-dev-1")
    assert result.name == "-home-u--cw-wt-abc-auto-dev-1", (
        f"Expected double-dash for .cw segment; got {result.name!r}"
    )


def test_claude_project_dir_matches_verified_real_path() -> None:
    """Exact encoding match for the worktree documented in GitHub issue #463.

    Real worktree: /home/matthew/.cw/wt/7dc983e2/auto-dev-463
    Wrong (single replace): -home-matthew-.cw-wt-7dc983e2-auto-dev-463
    Correct (double replace): -home-matthew--cw-wt-7dc983e2-auto-dev-463
    """
    from cw._util import claude_project_dir as _cpd

    result = _cpd("/home/matthew/.cw/wt/7dc983e2/auto-dev-463")
    assert result.name == "-home-matthew--cw-wt-7dc983e2-auto-dev-463"
    # Confirm the old single-replace encoding is different (would not exist)
    wrong = "/home/matthew/.cw/wt/7dc983e2/auto-dev-463".replace("/", "-")
    assert wrong != result.name


def test_transcript_recently_active_finds_dotted_worktree(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """_transcript_recently_active returns True for a ~/.cw/-style worktree.

    Regression for Issue #463: the old single-replace produced a path that
    didn't exist on disk, so the guard always returned False and the watchdog
    would reap active sessions.

    The worktree path contains a dot segment ('dot-cw') to reproduce the
    encoding mismatch without depending on the real ~/.cw directory.
    """
    from cw.reconcile import _transcript_recently_active

    # Worktree path with a dot-prefixed segment, mirroring ~/.cw/wt/...
    worktree = tmp_path / ".dot-cw" / "wt" / "abc123" / "auto-dev-1"
    worktree.mkdir(parents=True, exist_ok=True)

    # Build the project dir using the CORRECT double-replace encoding.
    project_dir = claude_project_dir(worktree)
    project_dir.mkdir(parents=True, exist_ok=True)

    # Write a transcript that is "recent" (mtime = now).
    session_uuid = "test-uuid-dotted"
    transcript = project_dir / f"{session_uuid}.jsonl"
    # Content-bearing timestamp (#1076): liveness now prefers this over mtime.
    now_ish = datetime.now(tz=UTC).isoformat()
    record = json.dumps(
        {
            "type": "assistant",
            "timestamp": now_ish,
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "still working"}],
            },
        }
    )
    transcript.write_text(record + "\n")

    sess = Session(
        id="dotted-wt-sess",
        name="client-a/auto-dev/DOTTED-1",
        client="client-a",
        purpose=SessionPurpose.IMPL,
        status=SessionStatus.ACTIVE,
        workspace_path=ClientConfig(
            name="client-a", workspace_path=tmp_path / "ws"
        ).workspace_path,
        worktree_path=worktree,
        surface_ref="live-ref",
        started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        claude_session_id=session_uuid,
    )

    now = datetime.now(tz=UTC)
    # With the correct encoding the transcript is found → recently active.
    assert _transcript_recently_active(sess, now, window_seconds=60), (
        "Expected transcript to be found for dotted worktree path; "
        f"project_dir={project_dir!r} exists={project_dir.is_dir()}"
    )


# ---------------------------------------------------------------------------
# GitHub #1076: content-timestamp liveness (metadata-only transcript writes)
# ---------------------------------------------------------------------------


def _mk_content_ts_session(
    sid: str, worktree: Path, started_at: datetime, surface_ref: str = "fake-short-id"
) -> Session:
    """Build a DAEMON ACTIVE session for the #1076 content-timestamp tests."""
    return _make_daemon_session(
        id=sid,
        name=f"client-a/auto-dev/{sid}",
        worktree_path=worktree,
        surface_ref=surface_ref,
        started_at=started_at,
    )


def test_transcript_recently_active_ignores_trailing_metadata_write(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A trailing metadata-only write must not falsely resurrect liveness (#1076).

    Claude Code appends non-conversational record types (``ai-title`` etc.)
    that bump the transcript's mtime without representing genuine activity.
    Liveness must be derived from the last content-bearing entry's timestamp,
    not from mtime — otherwise a stale session's counter falsely resets.
    """
    from cw.reconcile import _transcript_age_seconds, _transcript_recently_active

    home = Path.home()

    worktree = tmp_path / "wt-trailing-meta"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
    old_ts = now - timedelta(hours=3)

    _write_transcript_records(
        home,
        worktree,
        [
            {
                "type": "assistant",
                "timestamp": old_ts.isoformat(),
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "working"}],
                },
            },
            # Metadata-only record: no "message" field, bumps mtime on write.
            {"type": "ai-title", "title": "Fix the thing"},
        ],
    )

    sess = _mk_content_ts_session("trailing-meta-1", worktree, started_at)

    assert _transcript_recently_active(sess, now, window_seconds=60) is False

    age = _transcript_age_seconds(sess, now)
    assert age is not None
    assert abs(age - timedelta(hours=3).total_seconds()) < 5


def test_transcript_age_seconds_falls_back_to_mtime_without_content_timestamp(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """No parseable content timestamp anywhere → fall back to mtime (#1076).

    Reuses ``_write_idle_transcript`` unmodified: its single record is
    content-bearing (assistant + dict message) but carries no "timestamp"
    key, exactly the "no content signal available" fallback case.
    """
    from cw.reconcile import _transcript_age_seconds, _transcript_recently_active

    home = Path.home()

    worktree = tmp_path / "wt-fallback-mtime"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    _write_idle_transcript(home, worktree)

    sess = _mk_content_ts_session("fallback-mtime-1", worktree, started_at)

    now = datetime.now(tz=UTC)
    assert _transcript_recently_active(sess, now, window_seconds=60) is True
    age = _transcript_age_seconds(sess, now)
    assert age is not None
    assert age < 60


def test_transcript_recently_active_widens_to_subagent_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1283: a stale registered transcript but a fresh sibling subagent
    transcript in the same project dir -> recently active (widened lookup)."""
    from cw.reconcile import _transcript_recently_active

    home = Path.home()
    worktree = tmp_path / "wt-widen-active"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

    # Registered transcript (surface_ref-prefixed), stale but resolvable.
    reg = _write_idle_transcript(home, worktree, filename="fake-short-id-sess.jsonl")
    reg_ts = (started_at + timedelta(seconds=60)).timestamp()
    os.utime(reg, (reg_ts, reg_ts))
    # Sibling subagent transcript (own session id, NOT surface_ref-prefixed), fresh.
    sib = _write_idle_transcript(home, worktree, filename="subagent-abc.jsonl")
    sib_ts = (now - timedelta(seconds=30)).timestamp()
    os.utime(sib, (sib_ts, sib_ts))

    sess = _mk_content_ts_session("widen-active-1", worktree, started_at)

    assert _transcript_recently_active(sess, now) is True


def test_transcript_age_seconds_widens_to_subagent_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1283: age is computed from the FRESHER sibling, not the stale registered
    transcript."""
    from cw.reconcile import _transcript_age_seconds

    home = Path.home()
    worktree = tmp_path / "wt-widen-age"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

    reg = _write_idle_transcript(home, worktree, filename="fake-short-id-sess.jsonl")
    reg_ts = (started_at + timedelta(seconds=60)).timestamp()
    os.utime(reg, (reg_ts, reg_ts))
    sib = _write_idle_transcript(home, worktree, filename="subagent-abc.jsonl")
    sib_ts = (now - timedelta(seconds=30)).timestamp()
    os.utime(sib, (sib_ts, sib_ts))

    sess = _mk_content_ts_session("widen-age-1", worktree, started_at)

    age = _transcript_age_seconds(sess, now)
    assert age is not None
    assert abs(age - 30) < 5


def test_transcript_age_seconds_widens_to_nested_subagent_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1431: a fresh subagent transcript nested under a subdirectory (e.g.
    ``<uuid>/subagents/agent-x.jsonl``) must widen liveness too, not just a
    flat sibling -- the glob must be recursive."""
    from cw.reconcile import _transcript_age_seconds

    home = Path.home()
    worktree = tmp_path / "wt-widen-nested-age"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

    reg = _write_idle_transcript(home, worktree, filename="fake-short-id-sess.jsonl")
    reg_ts = (started_at + timedelta(seconds=60)).timestamp()
    os.utime(reg, (reg_ts, reg_ts))
    sib = _write_idle_transcript(
        home, worktree, filename="some-uuid/subagents/agent-abc.jsonl"
    )
    sib_ts = (now - timedelta(seconds=30)).timestamp()
    os.utime(sib, (sib_ts, sib_ts))

    sess = _mk_content_ts_session("widen-nested-age-1", worktree, started_at)

    age = _transcript_age_seconds(sess, now)
    assert age is not None
    assert abs(age - 30) < 5


def test_transcript_recently_active_ignores_stale_prior_session_transcript(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1283 regression guard: a sibling transcript from a PRIOR session (mtime
    before started_at) must NOT count -- the mtime > started_at guard is applied
    per-file across the whole glob, not just the registered transcript."""
    from cw.reconcile import _transcript_recently_active

    home = Path.home()
    worktree = tmp_path / "wt-widen-guard"
    # Session starts at 00:10; a prior-session sibling's mtime (00:09:30) is
    # recent relative to `now` (00:11:00) but predates this session's start.
    started_at = datetime(2026, 1, 1, 0, 10, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 11, 0, tzinfo=UTC)

    # No registered transcript for this session (surface_ref glob finds nothing).
    sib = _write_idle_transcript(home, worktree, filename="prior-subagent.jsonl")
    sib_ts = (started_at - timedelta(seconds=30)).timestamp()
    os.utime(sib, (sib_ts, sib_ts))

    sess = _mk_content_ts_session("widen-guard-1", worktree, started_at)

    assert _transcript_recently_active(sess, now) is False


def test_project_transcripts_latest_timestamp_isolates_one_bad_sibling(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1283 fix-cycle-1 regression guard: a stat() failure on ONE sibling
    transcript must not discard max_ts already found from other, valid
    siblings -- locks the per-candidate (not whole-loop) OSError isolation in
    _project_transcripts_latest_timestamp. Pre-fix, any single bad candidate
    aborted the whole glob scan and returned None."""
    from cw.reconcile import _transcript_recently_active

    home = Path.home()
    worktree = tmp_path / "wt-widen-partial-fail"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

    # No registered transcript resolvable for this session (surface_ref glob
    # finds nothing) -- isolates the assertion to the sibling-glob helper.
    good = _write_idle_transcript(home, worktree, filename="subagent-good.jsonl")
    good_ts = (now - timedelta(seconds=30)).timestamp()
    os.utime(good, (good_ts, good_ts))
    bad = _write_idle_transcript(home, worktree, filename="subagent-bad.jsonl")
    bad_ts = (now - timedelta(seconds=10)).timestamp()
    os.utime(bad, (bad_ts, bad_ts))

    real_stat = Path.stat
    stat_fail_msg = "simulated stat failure mid-glob"

    def _flaky_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self.name == "subagent-bad.jsonl":
            raise OSError(stat_fail_msg)
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", _flaky_stat)

    sess = _mk_content_ts_session("widen-partial-fail-1", worktree, started_at)

    assert _transcript_recently_active(sess, now) is True


def test_widened_transcript_timestamp_survives_primary_transcript_oserror(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1283 fix-cycle-1 regression guard: a stat() failure resolving the
    REGISTERED transcript must not prevent the sibling-glob fallback from
    being consulted -- locks the independent-computation ordering in
    _widened_transcript_timestamp. Pre-fix, the primary's OSError propagated
    before project_ts was ever computed."""
    from cw.reconcile import _transcript_age_seconds, _transcript_recently_active

    home = Path.home()
    worktree = tmp_path / "wt-widen-primary-fail"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

    # Fresh sibling transcript -- the widened fallback this fix protects.
    sib = _write_idle_transcript(home, worktree, filename="subagent-live.jsonl")
    sib_ts = (now - timedelta(seconds=30)).timestamp()
    os.utime(sib, (sib_ts, sib_ts))

    sess = _mk_content_ts_session("widen-primary-fail-1", worktree, started_at)

    # Force registered-transcript resolution to a nonexistent path so
    # _effective_transcript_timestamp's stat() raises OSError -- same
    # injection technique as test_transcript_age_seconds_oserror_returns_none
    # (tests/test_cli.py).
    fake_path = worktree / "does-not-exist.jsonl"
    monkeypatch.setattr(
        "cw.reconcile._shared._transcripts._locate_session_transcript",
        lambda *_a, **_kw: fake_path,
    )

    assert _transcript_recently_active(sess, now) is True
    age = _transcript_age_seconds(sess, now)
    assert age is not None
    assert abs(age - 30) < 5


def test_dirty_worktree_push_fires_once_not_per_tick_timed_out(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TIMED_OUT session with dirty worktree: push fires exactly once, not per tick.

    The first call routes the RUNNING task to BLOCKED_ON_USER and fires the
    push.  The second call finds the task already BLOCKED_ON_USER (not RUNNING)
    and must not fire again (#763).
    """
    wt_path = tmp_path / "wt-storm-to"
    sess = _mk_daemon_session_with_worktree(
        "storm-to", SessionStatus.TIMED_OUT, wt_path
    )
    save_state(CwState(sessions=[sess]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="storm-to",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="storm-to",
                )
            ]
        )
    )

    push_calls: list[tuple[str, str]] = []

    def _capture_push(name: str, client: str, **_kw: object) -> None:
        push_calls.append((name, client))

    monkeypatch.setattr("cw.reconcile._deps.fire_push_notification", _capture_push)
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/storm-to"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    revert_timed_out_prefetched()  # tick 1 — routes to BLOCKED_ON_USER, fires push
    revert_timed_out_prefetched()  # tick 2 — task is BLOCKED_ON_USER, must not re-fire
    revert_timed_out_prefetched()  # tick 3 — still BLOCKED_ON_USER, must not re-fire

    assert len(push_calls) == 1, (
        f"fire_push_notification must fire exactly once, fired {len(push_calls)} times"
    )


def test_dirty_worktree_push_silent_for_already_blocked_task(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal session with task already BLOCKED_ON_USER never fires push (#763)."""
    wt_path = tmp_path / "wt-storm-ab"
    sess = _mk_daemon_session_with_worktree(
        "storm-ab", SessionStatus.TIMED_OUT, wt_path
    )
    save_state(CwState(sessions=[sess]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="storm-ab",
                    client="client-a",
                    status=QueueItemStatus.BLOCKED_ON_USER,
                    session_id=None,  # already reverted
                )
            ]
        )
    )

    push_calls: list[tuple[str, str]] = []

    def _capture_push(name: str, client: str, **_kw: object) -> None:
        push_calls.append((name, client))

    monkeypatch.setattr("cw.reconcile._deps.fire_push_notification", _capture_push)
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/storm-ab"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    for _ in range(3):
        revert_timed_out_prefetched()

    assert push_calls == [], (
        f"fire_push_notification must not fire for already-BLOCKED_ON_USER task, "
        f"fired {len(push_calls)} times"
    )


def test_dirty_worktree_push_silent_for_no_task_terminal_session(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal session with dirty worktree, no task: push never fires (#763)."""
    wt_path = tmp_path / "wt-storm-nt"
    sess = _mk_daemon_session_with_worktree(
        "storm-nt", SessionStatus.TIMED_OUT, wt_path
    )
    save_state(CwState(sessions=[sess]))
    save_dev_queue(DevQueueStore(tasks=[]))  # no task at all

    push_calls: list[tuple[str, str]] = []

    def _capture_push(name: str, client: str, **_kw: object) -> None:
        push_calls.append((name, client))

    monkeypatch.setattr("cw.reconcile._deps.fire_push_notification", _capture_push)
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/storm-nt"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    for _ in range(3):
        revert_timed_out_prefetched()

    assert push_calls == [], (
        f"fire_push_notification must not fire for zombie session with no queue task, "
        f"fired {len(push_calls)} times"
    )


def test_dirty_worktree_push_fires_once_not_per_tick_completed_silent(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COMPLETED session with dirty worktree: push fires exactly once, not per tick.

    Mirrors test_dirty_worktree_push_fires_once_not_per_tick_timed_out but
    exercises the revert_completed_silent_tasks() code path (#763).
    """
    wt_path = tmp_path / "wt-storm-cs"
    sess = _mk_daemon_session_with_worktree(
        "storm-cs", SessionStatus.COMPLETED, wt_path
    )
    save_state(CwState(sessions=[sess]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="storm-cs",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="storm-cs",
                )
            ]
        )
    )

    push_calls: list[tuple[str, str]] = []

    def _capture_push(name: str, client: str, **_kw: object) -> None:
        push_calls.append((name, client))

    monkeypatch.setattr("cw.reconcile._deps.fire_push_notification", _capture_push)
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/storm-cs"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    revert_completed_silent_prefetched()  # tick 1 — BLOCKED_ON_USER, fires push
    revert_completed_silent_prefetched()  # tick 2 — already BLOCKED_ON_USER, no re-fire
    revert_completed_silent_prefetched()  # tick 3 — still BLOCKED_ON_USER, no re-fire

    assert len(push_calls) == 1, (
        f"fire_push_notification must fire exactly once on completed-silent path, "
        f"fired {len(push_calls)} times"
    )


class TestDetectPostReviewClean:
    """Unit tests for _detect_post_review_clean."""

    def test_returns_false_when_worktree_path_none(self, tmp_config_dir: Path) -> None:
        """Session with no worktree_path → False."""
        from cw.reconcile import _detect_post_review_clean

        sess = Session(
            id="sess-nopath",
            name="client-a/sess-nopath",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp/ws"),
            worktree_path=None,
            surface_ref="ref",
            started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        assert _detect_post_review_clean(sess) is False

    def test_returns_true_when_matching_event_present(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Event with correct session_id and stage=s3_review_complete → True."""
        from cw.events import record_event as _record_event
        from cw.reconcile import _detect_post_review_clean

        sess = Session(
            id="sess-match",
            name="client-a/sess-match",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp/ws"),
            worktree_path=tmp_path / "wt",
            surface_ref="ref",
            started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        _record_event(
            OrchestratorEventType.STAGE_ENTERED,
            {"session_id": "sess-match", "stage": _STAGE_REVIEW_COMPLETE},
        )
        assert _detect_post_review_clean(sess) is True

    def test_returns_false_when_no_matching_event(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No matching event → False."""
        from cw.reconcile import _detect_post_review_clean

        sess = Session(
            id="sess-nomatch",
            name="client-a/sess-nomatch",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp/ws"),
            worktree_path=tmp_path / "wt",
            surface_ref="ref",
            started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        # No event written
        assert _detect_post_review_clean(sess) is False

    def test_returns_false_on_read_events_exception(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """read_events raises → safe False."""
        from cw.reconcile import _detect_post_review_clean

        def _raise(*_a: object, **_kw: object) -> None:
            msg = "disk error"
            raise RuntimeError(msg)

        monkeypatch.setattr("cw.reconcile._shared._detectors.read_events", _raise)

        sess = Session(
            id="sess-exc",
            name="client-a/sess-exc",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp/ws"),
            worktree_path=tmp_path / "wt",
            surface_ref="ref",
            started_at=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        assert _detect_post_review_clean(sess) is False


class TestWorktreeDirtyReasonByPath:
    """Unit tests for _worktree_dirty_reason_by_path (#2118)."""

    def test_returns_reason_string_when_dirty(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Returns the exact reason string unsaved_work_reason produces."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(
            "cw.reconcile._deps.probe_checked_out_branch",
            lambda _p: OnBranch("auto-dev/reason-dirty"),
        )
        monkeypatch.setattr(
            "cw.reconcile._shared._worktree_evidence.get_client",
            lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
        )
        monkeypatch.setattr(
            "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
            lambda _c, _b, **_kw: "2 uncommitted path(s)",
        )

        result = _worktree_dirty_reason_by_path("client-a", tmp_path / "wt")
        assert result == "2 uncommitted path(s)"

    def test_returns_none_when_clean(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Returns None when unsaved_work_reason reports a clean worktree."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(
            "cw.reconcile._deps.probe_checked_out_branch",
            lambda _p: OnBranch("auto-dev/reason-clean"),
        )
        monkeypatch.setattr(
            "cw.reconcile._shared._worktree_evidence.get_client",
            lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
        )
        monkeypatch.setattr(
            "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
            lambda _c, _b, **_kw: None,
        )

        assert _worktree_dirty_reason_by_path("client-a", tmp_path / "wt") is None

    def test_none_path_reads_clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No path: clean, and nothing downstream runs. (``Path("")`` is
        ``Path(".")``, which is truthy, so ``None`` is the only empty path.)"""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, _raiser(AssertionError("branch called")))
        monkeypatch.setattr(_CLIENT_SEAM, _raiser(AssertionError("client called")))

        assert _worktree_dirty_reason_by_path("client-a", None) is None

    @pytest.mark.parametrize(
        "probe",
        [
            ProbeUnavailable(FileNotFoundError("gone")),
            DetachedHead(),
            NotARepository(),
        ],
        ids=["unavailable-oserror", "detached-head", "not-a-repository"],
    )
    def test_missing_directory_reads_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: BranchProbe
    ) -> None:
        """#2662 acceptance: a missing directory has nothing to protect."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: probe)
        monkeypatch.setattr(_CLIENT_SEAM, _raiser(AssertionError("client called")))

        assert _worktree_dirty_reason_by_path("client-a", tmp_path / "gone") is None

    @pytest.mark.parametrize(
        "probe",
        [DetachedHead(), NotARepository()],
        ids=["detached-head", "not-a-repository"],
    )
    def test_existing_directory_with_unresolved_branch_returns_named_park_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: BranchProbe
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: probe)

        assert _worktree_dirty_reason_by_path("client-a", tmp_path) == _UNRESOLVED

    def test_unknown_probe_result_is_a_bug_not_a_classification(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A value outside ``BranchProbe`` trips ``assert_never``, never reads clean."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: "auto-dev/raw-string")

        with pytest.raises(AssertionError):
            _worktree_dirty_reason_by_path("client-a", tmp_path)

    def test_unknown_client_returns_named_park_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch)
        monkeypatch.setattr(
            _CLIENT_SEAM,
            _raiser(
                UnknownClientError(
                    "Unknown client 'ghost'. Available: acme",
                    name="ghost",
                    available=("acme",),
                )
            ),
        )

        assert _worktree_dirty_reason_by_path("ghost", tmp_path) == (
            "dirty check unavailable: client 'ghost' is not in clients.yaml"
        )

    def test_unknown_client_with_no_clients_configured_defers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch)
        monkeypatch.setattr(
            _CLIENT_SEAM,
            _raiser(
                UnknownClientError(
                    "Unknown client 'ghost'. Available: (none configured)",
                    name="ghost",
                    available=(),
                )
            ),
        )

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("ghost", tmp_path)

        assert info.value.kind == "client"
        assert info.value.detail == (
            "UnknownClientError: Unknown client 'ghost'. Available: (none configured)"
        )

    @pytest.mark.parametrize(
        "exc",
        [
            ConfigValidationError("bad"),
            CwError("worse"),
            OSError("disk"),
            yaml.YAMLError("yaml"),
        ],
        ids=["validation", "cw-error", "os-error", "yaml-error"],
    )
    def test_client_config_errors_raise_client_probe_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch)
        monkeypatch.setattr(_CLIENT_SEAM, _raiser(exc))

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", tmp_path)

        assert info.value.kind == "client"
        assert info.value.detail == f"{type(exc).__name__}: {exc}"

    @pytest.mark.parametrize(
        "exc",
        [FileNotFoundError("no git"), PermissionError("denied")],
        ids=["not-found", "permission"],
    )
    def test_oserror_from_branch_lookup_on_existing_directory_raises_git_probe_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: OSError
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: ProbeUnavailable(exc))

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", tmp_path)

        assert info.value.kind == "git"
        assert info.value.detail == f"{type(exc).__name__}: {exc}"
        assert info.value.__cause__ is exc

    def test_oserror_from_branch_lookup_on_missing_directory_reads_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(
            _BRANCH_SEAM, lambda _p: ProbeUnavailable(PermissionError("denied"))
        )

        assert _worktree_dirty_reason_by_path("client-a", tmp_path / "gone") is None

    @pytest.mark.parametrize("exists", [True, False], ids=["existing", "missing"])
    def test_unrecognized_branch_lookup_failure_raises_git_probe_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool
    ) -> None:
        """Not an ``OSError``, so a deferral even on a missing directory."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        error = BranchLookupError(
            128, "fatal: detected dubious ownership in repository at '/x'"
        )
        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: ProbeUnavailable(error))
        path = tmp_path if exists else tmp_path / "gone"

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", path)

        assert info.value.kind == "git"
        assert info.value.detail == (
            "BranchLookupError: git branch --show-current exited 128: fatal:"
            " detected dubious ownership in repository at '/x'"
        )
        assert info.value.__cause__ is error

    @pytest.mark.parametrize(
        "exc",
        [
            CwError("cw"),
            WorktreeError("wt"),
            OSError("os"),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ],
        ids=["cw-error", "worktree-error", "os-error", "unicode-decode-error"],
    )
    def test_unsaved_work_probe_errors_raise_git_probe_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch)
        monkeypatch.setattr(_UNSAVED_SEAM, _raiser(exc))

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", tmp_path)

        assert info.value.kind == "git"
        assert info.value.detail == f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _fail_stat_on(
        monkeypatch: pytest.MonkeyPatch, target: Path, exc: OSError
    ) -> None:
        """Make ``target.stat()`` raise *exc*; ``Path.exists`` swallows it.

        ``Path.exists`` is replaced with the Python 3.14 behaviour (an
        ``OSError`` from ``stat`` reads as ``False``) so the test fails on a
        helper that trusts ``exists()`` even when run on Python 3.13.
        """
        real_stat = Path.stat

        def failing_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if self == target:
                raise exc
            return real_stat(self, follow_symlinks=follow_symlinks)

        def exists_314(self: Path, *, follow_symlinks: bool = True) -> bool:
            try:
                self.stat(follow_symlinks=follow_symlinks)
            except (OSError, ValueError):
                return False
            return True

        monkeypatch.setattr(Path, "stat", failing_stat)
        monkeypatch.setattr(Path, "exists", exists_314)

    @pytest.mark.parametrize("seam", ["raises", "returns-none"])
    def test_stat_permission_error_raises_git_probe_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: str
    ) -> None:
        """A path whose ``stat`` fails is not confirmed missing: it defers.

        Neither branch-lookup outcome (``OSError`` or ``None``) may read the
        path as missing when ``Path.exists`` swallows the error (3.14).
        """
        from cw.reconcile import _worktree_dirty_reason_by_path

        wt = tmp_path / "wt"
        wt.mkdir()
        self._fail_stat_on(monkeypatch, wt, PermissionError("denied"))
        probe: BranchProbe = (
            ProbeUnavailable(PermissionError("denied"))
            if seam == "raises"
            else DetachedHead()
        )
        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: probe)
        monkeypatch.setattr(_CLIENT_SEAM, _raiser(AssertionError("client called")))

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", wt)

        assert info.value.kind == "git"
        assert info.value.detail.startswith("PermissionError:")
        assert info.value.detail == "PermissionError: denied"

    @pytest.mark.parametrize("seam", ["raises", "returns-none"])
    def test_stat_not_a_directory_reads_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: str
    ) -> None:
        """``NotADirectoryError`` is confirmed absence, like a missing path."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        wt = tmp_path / "wt"
        wt.mkdir()
        self._fail_stat_on(monkeypatch, wt, NotADirectoryError("parent is a file"))
        probe: BranchProbe = (
            ProbeUnavailable(FileNotFoundError("gone"))
            if seam == "raises"
            else DetachedHead()
        )
        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: probe)
        monkeypatch.setattr(_CLIENT_SEAM, _raiser(AssertionError("client called")))

        assert _worktree_dirty_reason_by_path("client-a", wt) is None

    def test_stat_value_error_reads_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unrepresentable path (``ValueError``) is absent, as ``exists`` had it."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: DetachedHead())

        assert _worktree_dirty_reason_by_path("client-a", tmp_path / "a\0b") is None

    def test_really_missing_path_with_real_stat_reads_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No stubbed ``stat``: a path that does not exist reads clean."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        monkeypatch.setattr(_BRANCH_SEAM, lambda _p: DetachedHead())

        assert _worktree_dirty_reason_by_path("client-a", tmp_path / "gone") is None

    def test_probe_error_detail_keeps_only_the_first_message_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The event ``breadcrumbs`` promise: first line of the message only."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch)
        monkeypatch.setattr(
            _CLIENT_SEAM, _raiser(ConfigValidationError("first\nsecond"))
        )

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", tmp_path)

        assert info.value.detail == "ConfigValidationError: first"

    def test_probe_error_detail_cuts_a_long_first_line_to_the_detail_max(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The event ``breadcrumbs`` promise: at most ``_DETAIL_MAX`` characters."""
        from cw.reconcile import _worktree_dirty_reason_by_path
        from cw.reconcile._shared._worktree_evidence import _DETAIL_MAX

        stub_worktree_probe(monkeypatch)
        monkeypatch.setattr(_CLIENT_SEAM, _raiser(ConfigValidationError("x" * 300)))

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", tmp_path)

        prefix = "ConfigValidationError: "
        assert info.value.detail.startswith(prefix)
        assert info.value.detail[len(prefix) :] == "x" * _DETAIL_MAX
        assert _DETAIL_MAX == 200

    @pytest.mark.parametrize("seam", ["branch", "client", "unsaved"])
    def test_unexpected_exception_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seam: str
    ) -> None:
        """A genuine bug is not classified: it aborts the pass, as before."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch)
        target = {
            "branch": _BRANCH_SEAM,
            "client": _CLIENT_SEAM,
            "unsaved": _UNSAVED_SEAM,
        }[seam]
        monkeypatch.setattr(target, _raiser(RuntimeError("a bug")))

        with pytest.raises(RuntimeError, match="a bug"):
            _worktree_dirty_reason_by_path("client-a", tmp_path)


class TestWorktreeDirtyReasonRealGit:
    """#2662 R10: the strict branch lookup's classification on real git."""

    def test_non_git_directory_parks_with_named_cause(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        plain = tmp_path / "plain"
        plain.mkdir()
        stub_worktree_probe(monkeypatch, stub_branch=False)

        assert _worktree_dirty_reason_by_path("client-a", plain) == _UNRESOLVED

    def test_dangling_gitfile_parks_with_named_cause(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        dangling = tmp_path / "dangling"
        dangling.mkdir()
        (dangling / ".git").write_text("gitdir: /nonexistent/gitdir\n")
        stub_worktree_probe(monkeypatch, stub_branch=False)

        assert _worktree_dirty_reason_by_path("client-a", dangling) == _UNRESOLVED

    @pytest.mark.parametrize(
        "stderr",
        [
            "fatal: not a git repository (or any of the parent directories): .git\n",
            "fatal: gitfile does not point to a valid repository: /x/.git\n",
            "fatal: invalid gitfile format: /x/.git\n",
        ],
        ids=["not-a-repo", "dangling-gitfile", "invalid-gitfile"],
    )
    def test_allowlisted_repo_fault_phrase_parks_with_named_cause(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str
    ) -> None:
        """Hermetic: each known phrase parks, independent of the host git."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        def _fake_run(
            args: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 128, "", stderr)

        monkeypatch.setattr(_GIT_SUBPROCESS_RUN, _fake_run)
        stub_worktree_probe(monkeypatch, stub_branch=False)

        assert _worktree_dirty_reason_by_path("client-a", tmp_path) == _UNRESOLVED

    def test_unrecognized_stderr_defers_instead_of_parking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hermetic: an unknown message may be host-global, so it defers."""
        from cw.reconcile import _worktree_dirty_reason_by_path

        def _fake_run(
            args: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: something new\n")

        monkeypatch.setattr(_GIT_SUBPROCESS_RUN, _fake_run)
        stub_worktree_probe(monkeypatch, stub_branch=False)

        with pytest.raises(WorktreeProbeError) as info:
            _worktree_dirty_reason_by_path("client-a", tmp_path)

        assert info.value.kind == "git"

    def test_detached_head_parks_with_named_cause(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        repo = make_git_repo("repo")
        git_in(repo, "checkout", "--detach")
        stub_worktree_probe(monkeypatch, stub_branch=False)

        assert _worktree_dirty_reason_by_path("client-a", repo) == _UNRESOLVED

    def test_real_branch_proceeds_to_unsaved_work_probe(
        self,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        repo = make_git_repo("repo2")
        stub_worktree_probe(monkeypatch, stub_branch=False)
        assert _worktree_dirty_reason_by_path("client-a", repo) is None

        stub_worktree_probe(
            monkeypatch, stub_branch=False, reason="2 uncommitted path(s)"
        )
        assert _worktree_dirty_reason_by_path("client-a", repo) == (
            "2 uncommitted path(s)"
        )

    def test_missing_directory_reads_clean_with_real_git(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.reconcile import _worktree_dirty_reason_by_path

        stub_worktree_probe(monkeypatch, stub_branch=False)

        assert _worktree_dirty_reason_by_path("client-a", tmp_path / "gone") is None


class TestReadUnresolvedSubagentSpawn:
    """Unit tests for _read_unresolved_subagent_spawn (#1646).

    Fail-open in one direction only: every ambiguous outcome (no file, no key,
    corrupt JSON, wrong types, no path at all) must read False. Reporting a
    spawn as unresolved on ambiguous evidence would park healthy tickets.
    """

    @staticmethod
    def _write_context(worktree: Path, payload: object) -> None:
        (worktree / ".claude").mkdir(parents=True, exist_ok=True)
        (worktree / HOOK_CONTEXT_RELATIVE_PATH).write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def test_true_when_marker_present(self, tmp_path: Path) -> None:
        """unresolved_count > 0 → True."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        self._write_context(tmp_path, {"agent_spawn_stamp": {"unresolved_count": 1}})
        assert _read_unresolved_subagent_spawn(tmp_path) is True

    def test_false_when_count_is_zero(self, tmp_path: Path) -> None:
        """A resolved spawn (count back to 0) → False."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        self._write_context(tmp_path, {"agent_spawn_stamp": {"unresolved_count": 0}})
        assert _read_unresolved_subagent_spawn(tmp_path) is False

    def test_false_when_absent(self, tmp_path: Path) -> None:
        """A pre-v5 context with no stamp key at all → False (legacy shape)."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        self._write_context(tmp_path, {"schema_version": 4, "session_id": "x"})
        assert _read_unresolved_subagent_spawn(tmp_path) is False

    def test_false_when_stamp_is_not_a_dict(self, tmp_path: Path) -> None:
        """A stamp key holding a scalar → False, not a crash."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        self._write_context(tmp_path, {"agent_spawn_stamp": 3})
        assert _read_unresolved_subagent_spawn(tmp_path) is False

    def test_false_when_count_is_bool(self, tmp_path: Path) -> None:
        """``True`` is an int in Python — it must not read as a live count."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        self._write_context(tmp_path, {"agent_spawn_stamp": {"unresolved_count": True}})
        assert _read_unresolved_subagent_spawn(tmp_path) is False

    def test_fail_open_on_malformed_json(self, tmp_path: Path) -> None:
        """A corrupt cw-context.json → False, never raises."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        (tmp_path / ".claude").mkdir(parents=True)
        (tmp_path / HOOK_CONTEXT_RELATIVE_PATH).write_text(
            "{ truncated", encoding="utf-8"
        )
        assert _read_unresolved_subagent_spawn(tmp_path) is False

    def test_fail_open_on_non_dict_context(self, tmp_path: Path) -> None:
        """A context that parses to a list → False."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        self._write_context(tmp_path, [])
        assert _read_unresolved_subagent_spawn(tmp_path) is False

    def test_fail_open_on_missing_file(self, tmp_path: Path) -> None:
        """A worktree with no .claude/cw-context.json → False."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        assert _read_unresolved_subagent_spawn(tmp_path / "gone") is False

    def test_fail_open_on_missing_worktree_path(self) -> None:
        """worktree_path=None → False."""
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        assert _read_unresolved_subagent_spawn(None) is False

    def test_read_unresolved_unchanged_by_last_stamped_at(self, tmp_path: Path) -> None:
        """Regression guard (#2012): the age refactor must not move this reader.

        ``_read_unresolved_subagent_spawn`` keeps its crash-detection contract
        — any outstanding stamp reads True regardless of how old it is — so
        the phantom sweep's callers see byte-identical behavior.
        """
        from cw.reconcile._shared import _read_unresolved_subagent_spawn

        ancient = (datetime(2020, 1, 1, tzinfo=UTC)).isoformat()
        self._write_context(
            tmp_path,
            {
                "agent_spawn_stamp": {
                    "unresolved_count": 1,
                    "last_stamped_at": ancient,
                }
            },
        )
        assert _read_unresolved_subagent_spawn(tmp_path) is True


class TestUnresolvedSubagentSpawnAgeSeconds:
    """Unit tests for ``_unresolved_subagent_spawn_age_seconds`` (#2012).

    The age sibling of ``_read_unresolved_subagent_spawn``: it answers "how
    long has this worktree's oldest unresolved subagent spawn been
    outstanding", which is what bounds the liveness sweep's distress
    suppression. Fail-open (``None``) in the same direction as its sibling —
    an unreadable/unparseable stamp reads as "no bound available", which the
    caller treats as "do not suppress", never as "suppress forever".
    """

    _write_context = staticmethod(TestReadUnresolvedSubagentSpawn._write_context)

    def test_none_when_count_is_zero(self, tmp_path: Path) -> None:
        """No outstanding spawn → no age to report."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        self._write_context(
            tmp_path,
            {
                "agent_spawn_stamp": {
                    "unresolved_count": 0,
                    "last_stamped_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
                }
            },
        )
        now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
        assert _unresolved_subagent_spawn_age_seconds(tmp_path, now) is None

    def test_returns_elapsed_seconds_for_outstanding_spawn(
        self, tmp_path: Path
    ) -> None:
        """count > 0 with a parseable stamp → seconds since last_stamped_at."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        stamped_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        self._write_context(
            tmp_path,
            {
                "agent_spawn_stamp": {
                    "unresolved_count": 1,
                    "last_stamped_at": stamped_at.isoformat(),
                }
            },
        )
        now = stamped_at + timedelta(minutes=42)

        assert _unresolved_subagent_spawn_age_seconds(tmp_path, now) == 42 * 60

    def test_naive_last_stamped_at_treated_as_utc(self, tmp_path: Path) -> None:
        """A tz-naive stamp must not raise on the aware/naive subtraction."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        stamped_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
        self._write_context(
            tmp_path,
            {
                "agent_spawn_stamp": {
                    "unresolved_count": 1,
                    "last_stamped_at": stamped_at.replace(tzinfo=None).isoformat(),
                }
            },
        )
        now = stamped_at + timedelta(minutes=5)

        assert _unresolved_subagent_spawn_age_seconds(tmp_path, now) == 5 * 60

    def test_none_when_last_stamped_at_missing(self, tmp_path: Path) -> None:
        """An outstanding spawn with no timestamp is unbounded → None."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        self._write_context(tmp_path, {"agent_spawn_stamp": {"unresolved_count": 1}})
        now = datetime(2026, 1, 1, tzinfo=UTC)

        assert _unresolved_subagent_spawn_age_seconds(tmp_path, now) is None

    def test_none_when_last_stamped_at_unparseable(self, tmp_path: Path) -> None:
        """A malformed timestamp fails open, never raises."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        self._write_context(
            tmp_path,
            {
                "agent_spawn_stamp": {
                    "unresolved_count": 1,
                    "last_stamped_at": "not-a-timestamp",
                }
            },
        )
        now = datetime(2026, 1, 1, tzinfo=UTC)

        assert _unresolved_subagent_spawn_age_seconds(tmp_path, now) is None

    def test_none_on_malformed_context(self, tmp_path: Path) -> None:
        """A corrupt cw-context.json → None, matching the sibling's fail-open."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        (tmp_path / ".claude").mkdir(parents=True)
        (tmp_path / HOOK_CONTEXT_RELATIVE_PATH).write_text(
            "{ truncated", encoding="utf-8"
        )
        now = datetime(2026, 1, 1, tzinfo=UTC)

        assert _unresolved_subagent_spawn_age_seconds(tmp_path, now) is None

    def test_none_on_missing_worktree_path(self) -> None:
        """worktree_path=None → None."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds

        now = datetime(2026, 1, 1, tzinfo=UTC)

        assert _unresolved_subagent_spawn_age_seconds(None, now) is None

    def test_session_id_key_changes_nothing_for_the_age_readers(
        self, tmp_path: Path
    ) -> None:
        """#2715: the extra ``session_id`` sub-key is invisible to the age
        reader and the fail-open draining veto (both keep their results)."""
        from cw.reconcile._shared import _unresolved_subagent_spawn_age_seconds
        from cw.reconcile.idle._detect import _background_work_still_draining

        stamped_at = datetime(2026, 1, 1, tzinfo=UTC)
        _write_agent_spawn_stamp(
            tmp_path, unresolved_count=1, stamped_at=stamped_at, session_id="s1"
        )
        session = _make_daemon_session(id="s1", worktree_path=tmp_path)
        config = OrchestratorConfig()

        young = stamped_at + timedelta(minutes=5)
        old = stamped_at + timedelta(minutes=31)
        assert _unresolved_subagent_spawn_age_seconds(tmp_path, young) == 5 * 60
        assert _background_work_still_draining(session, now=young, config=config)
        assert not _background_work_still_draining(session, now=old, config=config)


class TestAgentSpawnStampSessionId:
    """Unit tests for ``_agent_spawn_stamp_session_id`` (#2715)."""

    _write_context = staticmethod(TestReadUnresolvedSubagentSpawn._write_context)

    def test_returns_the_stamped_session_id(self, tmp_path: Path) -> None:
        from cw.reconcile._shared import _agent_spawn_stamp_session_id

        _write_agent_spawn_stamp(
            tmp_path,
            unresolved_count=1,
            stamped_at=datetime(2026, 1, 1, tzinfo=UTC),
            session_id="abc12345",
        )

        assert _agent_spawn_stamp_session_id(tmp_path) == "abc12345"

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"agent_spawn_stamp": "not-a-dict"},
            {"agent_spawn_stamp": {"unresolved_count": 1}},
            {"agent_spawn_stamp": {"unresolved_count": 1, "session_id": ""}},
            {"agent_spawn_stamp": {"unresolved_count": 1, "session_id": 7}},
            {"agent_spawn_stamp": {"unresolved_count": 1, "session_id": None}},
            [1, 2],
        ],
        ids=[
            "no-stamp",
            "non-dict-stamp",
            "missing-id",
            "empty-id",
            "int-id",
            "null-id",
            "non-object-context",
        ],
    )
    def test_none_for_unusable_shapes(self, tmp_path: Path, payload: object) -> None:
        from cw.reconcile._shared import _agent_spawn_stamp_session_id

        (tmp_path / ".claude").mkdir(parents=True)
        (tmp_path / HOOK_CONTEXT_RELATIVE_PATH).write_text(
            json.dumps(payload), encoding="utf-8"
        )

        assert _agent_spawn_stamp_session_id(tmp_path) is None

    def test_none_on_malformed_json(self, tmp_path: Path) -> None:
        from cw.reconcile._shared import _agent_spawn_stamp_session_id

        (tmp_path / ".claude").mkdir(parents=True)
        (tmp_path / HOOK_CONTEXT_RELATIVE_PATH).write_text(
            "{ truncated", encoding="utf-8"
        )

        assert _agent_spawn_stamp_session_id(tmp_path) is None

    def test_none_on_missing_worktree(self, tmp_path: Path) -> None:
        from cw.reconcile._shared import _agent_spawn_stamp_session_id

        assert _agent_spawn_stamp_session_id(tmp_path / "gone") is None

    def test_none_on_none_path(self) -> None:
        from cw.reconcile._shared import _agent_spawn_stamp_session_id

        assert _agent_spawn_stamp_session_id(None) is None


# ---------------------------------------------------------------------------
# _locate_session_transcript tests (GitHub #541)
# ---------------------------------------------------------------------------


def _make_locate_session(
    *,
    worktree: Path,
    started_at: datetime,
    surface_ref: str | None = "abcd1234",
    claude_session_id: str | None = None,
) -> Session:
    """Build a minimal DAEMON ACTIVE session for locate-transcript tests."""
    return _make_daemon_session(
        id="test-locate",
        name="client-a/impl",
        worktree_path=worktree,
        surface_ref=surface_ref,
        claude_session_id=claude_session_id,
        started_at=started_at,
    )


def test_locate_by_csid_returns_path(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """claude_session_id set and file exists → returns that path."""
    from cw.reconcile import _locate_session_transcript

    home = Path.home()

    worktree = tmp_path / "wt-csid"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        claude_session_id="full-csid-uuid",
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)
    transcript = project_dir / "full-csid-uuid.jsonl"
    transcript.write_text("{}\n")

    result = _locate_session_transcript(sess)
    assert result == transcript


def test_locate_by_csid_missing_file(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """claude_session_id set but file absent → None."""
    from cw.reconcile import _locate_session_transcript

    home = Path.home()

    worktree = tmp_path / "wt-csid-missing"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        claude_session_id="missing-csid",
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)
    # No transcript written.

    result = _locate_session_transcript(sess)
    assert result is None


def test_locate_by_surface_ref_precise_glob(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """surface_ref set, matching file mtime > started_at → returns Path."""
    from cw.reconcile import _locate_session_transcript

    home = Path.home()

    worktree = tmp_path / "wt-sref"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        surface_ref="abcd1234",
        claude_session_id=None,
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)
    transcript = project_dir / "abcd1234-full-uuid.jsonl"
    transcript.write_text("{}\n")
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    result = _locate_session_transcript(sess)
    assert result == transcript


def test_locate_excludes_sibling_by_prefix(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """Reused-worktree scenario: sibling transcript (different surface_ref,
    mtime NEWER than target's started_at) does NOT win; the target's own
    transcript is returned.  Proves the prefix-scoping (not just the mtime
    guard) excludes the sibling.  See GitHub #541.
    """
    from cw.reconcile import _locate_session_transcript

    home = Path.home()

    worktree = tmp_path / "wt-sibling"
    started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        surface_ref="abcd1234",
        claude_session_id=None,
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)

    # Sibling transcript: DIFFERENT surface_ref prefix, but mtime AFTER started_at.
    # If only the mtime guard were applied (not the prefix glob), this would be
    # picked as the newest candidate.
    sibling = project_dir / "zzzzzzzz-other-session.jsonl"
    sibling.write_text("{}\n")
    sibling_ts = started_at.timestamp() + 120  # newer than target's started_at
    os.utime(str(sibling), (sibling_ts, sibling_ts))

    # Target transcript: correct surface_ref prefix, mtime after started_at.
    target = project_dir / "abcd1234-full-uuid.jsonl"
    target.write_text("{}\n")
    target_ts = started_at.timestamp() + 60  # after started_at, but older than sibling
    os.utime(str(target), (target_ts, target_ts))

    result = _locate_session_transcript(sess)
    # Must return the TARGET transcript, not the newer sibling.
    assert result == target
    assert result != sibling


def test_locate_stale_mtime_returns_none(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """surface_ref set, matching file exists but mtime <= started_at → None."""
    from cw.reconcile import _locate_session_transcript

    home = Path.home()

    worktree = tmp_path / "wt-stale-sref"
    started_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        surface_ref="abcd1234",
        claude_session_id=None,
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)
    transcript = project_dir / "abcd1234-uuid.jsonl"
    transcript.write_text("{}\n")
    # Stamp BEFORE started_at.
    stale_ts = started_at.timestamp() - 3600
    os.utime(str(transcript), (stale_ts, stale_ts))

    result = _locate_session_transcript(sess)
    assert result is None


def test_locate_no_surface_ref_no_csid(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """Both surface_ref and claude_session_id are None → None (no fallback)."""
    from cw.reconcile import _locate_session_transcript

    home = Path.home()

    worktree = tmp_path / "wt-no-ids"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        surface_ref=None,
        claude_session_id=None,
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)
    # Write a transcript that would be picked by an unscoped *.jsonl glob.
    unscoped = project_dir / "some-uuid.jsonl"
    unscoped.write_text("{}\n")
    after_ts = started_at.timestamp() + 60
    os.utime(str(unscoped), (after_ts, after_ts))

    # Should NOT fall back to unscoped glob — returns None.
    result = _locate_session_transcript(sess)
    assert result is None


def test_csid_from_transcript_via_helper(
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """_csid_from_transcript delegates to _locate_session_transcript; returns stem."""
    from cw.reconcile import _csid_from_transcript

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-csid-helper"
    surface_ref = "abcd1234"
    full_stem = f"{surface_ref}-full-uuid-xxxx"
    sess = _make_locate_session(
        worktree=worktree,
        started_at=started_at,
        surface_ref=surface_ref,
        claude_session_id=None,
    )

    encoded = str(worktree).replace("/", "-").replace(".", "-")
    project_dir = home / ".claude" / "projects" / encoded
    project_dir.mkdir(parents=True)
    transcript = project_dir / f"{full_stem}.jsonl"
    transcript.write_text("{}\n")
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    result = _csid_from_transcript(sess)
    assert result == full_stem


# ---------------------------------------------------------------------------
# _parse_sentinel_from_blocks — last-match + documented-example skip (#591)
# ---------------------------------------------------------------------------


def _documented_example_salvage_payload() -> dict[str, Any]:
    """Payload matching the illustrative example in the /auto-dev skill prompt."""
    return {
        "schema_version": 4,
        "ticket_id": "PROJ-1234",
        "status": "shipped",
        "stage_reached": "stage5_post_create",
        "scope": {
            "tier": "small",
            "files": 3,
            "lines_estimate": 42,
            "lines_actual": 47,
            "forbidden_touched": False,
        },
        "plan_source": "linear_existing",
        "branch": "dev/proj-1234-fix-login",
        "worktree_path": "~/.cw/wt/abc/auto-dev-proj-1234",
        "fork_point_sha": "abc1234",
        "commits": ["sha1", "sha2"],
        "pr": {
            "number": 42,
            "url": "https://github.com/.../pull/42",
            "auto_merge": True,
            "base": "main",
        },
        "review": {"must_fix_initial": 0, "should_fix": 1, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "MEDIUM",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "blocker": None,
        "next_actions": ["wait_for_ci"],
    }


def _make_sentinel_record(payload: dict[str, Any]) -> dict[str, Any]:
    """Build an assistant record wrapping *payload* as a sentinel text block."""
    body = json.dumps(payload)
    frame = f"<<<AUTO_DEV_RESULT\n{body}\nAUTO_DEV_RESULT>>>\n"
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": f"narrative\n{frame}"}],
        },
    }


def test_parse_sentinel_from_blocks_last_match_skips_documented_example(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Multi-block: documented example first, real sentinel second → real one returned.

    Regression for GitHub #591: the live-guard monitor latched onto the
    illustrative pr=42/PROJ-1234 example block instead of the real result.
    last-match + is_documented_example skip must return the real sentinel.
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    home = Path.home()
    worktree = tmp_path / "wt-591"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    example_record = _make_sentinel_record(_documented_example_salvage_payload())
    path = _write_salvage_transcript(
        home,
        worktree,
        "claude-591",
        _shipped_salvage_payload(),
        extra_records=[example_record],
    )
    sess = _mk_headless_daemon_session("591", worktree, started_at)
    save_state(CwState(sessions=[sess]))

    result = _parse_sentinel_from_blocks(path)
    assert isinstance(result, AutoDevResult)
    assert result.ticket_id == "salv-1"
    assert result.pr is not None
    assert result.pr.number == 99


def test_parse_sentinel_from_blocks_example_only_returns_none(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Only the documented example block present → treated as no sentinel (None).

    Regression for GitHub #591: a freshly-spawned session with only the
    prompt's illustrative block should not report as shipped.
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    home = Path.home()
    worktree = tmp_path / "wt-591b"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    path = _write_salvage_transcript(
        home,
        worktree,
        "claude-591b",
        _documented_example_salvage_payload(),
    )
    sess = _mk_headless_daemon_session("591b", worktree, started_at)
    save_state(CwState(sessions=[sess]))

    result = _parse_sentinel_from_blocks(path)
    assert result is None


# ---------------------------------------------------------------------------
# _parse_sentinel_from_blocks — placeholder doc-example skip (GitHub #1266)
# ---------------------------------------------------------------------------

# Verbatim auto-dev-impl.md "Stage 2 Completion" worked example: ticket_id
# and status are angle-bracket placeholders. Fails schema validation (status
# not a known enum value) and, absent the fix, would parse to
# BlockedResult(status_unknown) -- landing a RUNNING task terminal-FAILED.
_PLACEHOLDER_EXAMPLE_BLOCK = (
    "<<<AUTO_DEV_RESULT\n"
    "{\n"
    '  "schema_version": 4,\n'
    '  "ticket_id": "<ticket-id>",\n'
    '  "status": "<stage_complete | blocked>",\n'
    '  "stage_reached": "stage2_impl",\n'
    '  "scope": {"tier": "<small|large>", "files": 0, "lines_estimate": 0,'
    ' "lines_actual": 0, "forbidden_touched": false},\n'
    '  "plan_source": "<github_issue_existing | generated | free_text | none>",\n'
    '  "branch": "<branch-name>",\n'
    '  "worktree_path": "<session worktree path>",\n'
    '  "fork_point_sha": "<fork point sha>",\n'
    '  "commits": ["<sha1>", "<sha2>"],\n'
    '  "pr": null,\n'
    '  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},\n'
    '  "health": {\n'
    '    "lowest_agent_confidence": "<HIGH|MEDIUM|LOW>",\n'
    '    "any_incomplete_risk": false,\n'
    '    "shortcuts": [],\n'
    '    "recommendation": "PROCEED",\n'
    '    "downgrade_applied": false,\n'
    '    "fix_loop_escalated": false\n'
    "  },\n"
    '  "friction_highlights": [],\n'
    '  "ambiguities": [],\n'
    '  "blocker": null,\n'
    '  "prior_pr_warnings": [],\n'
    '  "next_actions": []\n'
    "}\n"
    "AUTO_DEV_RESULT>>>"
)


def _write_raw_sentinel_transcript(path: Path, texts: list[str]) -> None:
    """Write a transcript at *path*, one assistant-text record per entry.

    Takes pre-built raw sentinel-block text directly rather than a payload
    dict -- GitHub #1266's placeholder tests need exact fidelity to the
    verbatim doc-example text, which is not valid against any AutoDevResult
    payload shape (its values are unresolved template placeholders).
    """
    records = [
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": f"narrative\n{text}"}],
            },
        }
        for text in texts
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def test_parse_sentinel_from_blocks_placeholder_example_only_returns_none(
    tmp_path: Path,
) -> None:
    """GitHub #1266: only the doc-example placeholder block present -> None.

    Absent the raw-text pre-parse skip, this would parse to
    BlockedResult(status_unknown) since is_documented_example() cannot
    inspect a BlockedResult's fields (it has none matching the check).
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    _write_raw_sentinel_transcript(path, [_PLACEHOLDER_EXAMPLE_BLOCK])

    assert _parse_sentinel_from_blocks(path) is None


def test_parse_sentinel_from_blocks_placeholder_then_real_returns_real(
    tmp_path: Path,
) -> None:
    """GitHub #1266: placeholder block then a real sentinel -> the real result.

    Confirms last-match semantics survive the new placeholder skip.
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    real_payload = _stage_complete_payload()
    real_frame = f"<<<AUTO_DEV_RESULT\n{json.dumps(real_payload)}\nAUTO_DEV_RESULT>>>"
    _write_raw_sentinel_transcript(path, [_PLACEHOLDER_EXAMPLE_BLOCK, real_frame])

    result = _parse_sentinel_from_blocks(path)
    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"


def test_placeholder_sentinel_does_not_fail_running_task(tmp_path: Path) -> None:
    """GitHub #1266 acceptance test: a placeholder-only transcript must never
    reach _apply_sentinel_to_task and land a RUNNING task FAILED.

    Two-part proof (a literal "call _parse_sentinel_from_blocks, then call
    _apply_sentinel_to_task" chain is not a valid third step here: the scan
    correctly returns None for a placeholder-only transcript, and
    _apply_sentinel_to_task's own signature -- sentinel: AutoDevResult |
    BlockedResult, no Optional -- rejects None. A live call with a None
    result would be a mypy --strict violation, not a demonstration; the
    None return, combined with that signature, IS the safety proof):
    1. Directly parsing the verbatim placeholder text (bypassing the scan
       loop's skip) confirms it WOULD produce BlockedResult(status_unknown)
       -- documents the bug mechanism this fix closes.
    2. The scan loop (_parse_sentinel_from_blocks) returns None for a
       placeholder-only transcript. Every real ROUTE_EMITTED_SENTINEL caller
       (idle.py, stalled.py, phantom.py) guards on `if parsed is not None`
       before invoking _apply_sentinel_to_task, so a None return makes the
       call structurally skipped in production -- and, per the signature
       above, structurally impossible to make otherwise. A RUNNING task can
       therefore never be routed to FAILED off this block.
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    # Part 1: prove the bug mechanism (unresolved placeholder -> status_unknown).
    direct = parse_stdout(_PLACEHOLDER_EXAMPLE_BLOCK)
    assert isinstance(direct, BlockedResult)
    assert direct.blocker.reason == "status_unknown"

    # Part 2: the scan loop must never surface it as a routable result.
    path = tmp_path / "transcript.jsonl"
    _write_raw_sentinel_transcript(path, [_PLACEHOLDER_EXAMPLE_BLOCK])
    assert _parse_sentinel_from_blocks(path) is None


def test_1258_shape_placeholder_then_delayed_real_sentinel(tmp_path: Path) -> None:
    """GitHub #1266 / #1258 timeline: placeholder at T, real sentinel at T+1.

    A worker quotes the doc example while narrating, then emits the real
    stage_complete sentinel later in the same transcript -- the scan must
    return the real result, not None and not the placeholder's BlockedResult.
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    real_payload = _stage_complete_payload()
    real_frame = f"<<<AUTO_DEV_RESULT\n{json.dumps(real_payload)}\nAUTO_DEV_RESULT>>>"
    _write_raw_sentinel_transcript(path, [_PLACEHOLDER_EXAMPLE_BLOCK, real_frame])

    result = _parse_sentinel_from_blocks(path)
    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"
    assert result.ticket_id == real_payload["ticket_id"]


# ---------------------------------------------------------------------------
# _parse_sentinel_from_blocks — last real block wins WITHIN one text (#2515)
# ---------------------------------------------------------------------------

_TRUNCATED_SENTINEL_FRAME = '<<<AUTO_DEV_RESULT\n{"schema_version": 4, "tick'


def _sentinel_frame(payload: dict[str, Any]) -> str:
    return f"<<<AUTO_DEV_RESULT\n{json.dumps(payload)}\nAUTO_DEV_RESULT>>>"


def test_parse_sentinel_from_blocks_two_real_blocks_in_one_text_yield_the_last(
    tmp_path: Path,
) -> None:
    """A salvage chunk with two real blocks used to collapse to
    ``multiple_result_blocks`` (requeued); the last block is now the result.
    """
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = (
        _sentinel_frame(_shipped_salvage_payload())
        + "\nand then, finally:\n"
        + _sentinel_frame(_stage_complete_payload())
    )
    _write_raw_sentinel_transcript(path, [text])

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"


def test_parse_sentinel_from_blocks_example_then_real_in_one_text_returns_real(
    tmp_path: Path,
) -> None:
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = (
        _sentinel_frame(_documented_example_salvage_payload())
        + "\n"
        + _sentinel_frame(_stage_complete_payload())
    )
    _write_raw_sentinel_transcript(path, [text])

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"


def test_parse_sentinel_from_blocks_real_then_example_in_one_text_returns_real(
    tmp_path: Path,
) -> None:
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = (
        _sentinel_frame(_stage_complete_payload())
        + "\n"
        + _sentinel_frame(_documented_example_salvage_payload())
    )
    _write_raw_sentinel_transcript(path, [text])

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"


def test_parse_sentinel_from_blocks_placeholder_and_real_in_one_text_returns_real(
    tmp_path: Path,
) -> None:
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = (
        _PLACEHOLDER_EXAMPLE_BLOCK + "\n" + _sentinel_frame(_stage_complete_payload())
    )
    _write_raw_sentinel_transcript(path, [text])

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"


def test_parse_sentinel_from_blocks_example_only_in_one_text_returns_none(
    tmp_path: Path,
) -> None:
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = (
        _sentinel_frame(_documented_example_salvage_payload())
        + "\n"
        + _PLACEHOLDER_EXAMPLE_BLOCK
    )
    _write_raw_sentinel_transcript(path, [text])

    assert _parse_sentinel_from_blocks(path) is None


def test_parse_sentinel_from_blocks_malformed_last_block_is_the_final_word(
    tmp_path: Path,
) -> None:
    """An unusable LAST block is reported, never replaced by an earlier valid one."""
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = _sentinel_frame(_stage_complete_payload()) + "\n" + _MALFORMED_SENTINEL_BLOCK
    _write_raw_sentinel_transcript(path, [text])

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, BlockedResult)
    assert result.blocker.reason != "multiple_result_blocks"


def test_parse_sentinel_from_blocks_malformed_record_after_real_record_wins(
    tmp_path: Path,
) -> None:
    """Cross-record last-wins is preserved: the later record decides."""
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    _write_raw_sentinel_transcript(
        path, [_sentinel_frame(_stage_complete_payload()), _MALFORMED_SENTINEL_BLOCK]
    )

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, BlockedResult)


def test_parse_sentinel_from_blocks_truncated_frame_after_real_block_keeps_real(
    tmp_path: Path,
) -> None:
    """A cut-off trailing frame reads as no sentinel, not as a BlockedResult."""
    from cw.reconcile._shared import _parse_sentinel_from_blocks

    path = tmp_path / "transcript.jsonl"
    text = _sentinel_frame(_stage_complete_payload()) + "\n" + _TRUNCATED_SENTINEL_FRAME
    _write_raw_sentinel_transcript(path, [text])

    result = _parse_sentinel_from_blocks(path)

    assert isinstance(result, AutoDevResult)
    assert result.status == "stage_complete"


_TWO_LAYER_SURFACE_REF = "surf1234"
_TWO_LAYER_STARTED_AT = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


def _write_two_layer_sentinel_transcript(
    path: Path, status: str, ticket_id: str
) -> None:
    """Write a minimal sentinel-bearing JSONL to path."""
    payload = _make_terminal_payload(status, ticket_id)
    body = json.dumps(payload)
    frame = f"<<<AUTO_DEV_RESULT\n{body}\nAUTO_DEV_RESULT>>>\n"
    record = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": frame}],
        },
    }
    path.write_text(json.dumps(record) + "\n")


def _write_two_layer_no_sentinel_transcript(path: Path) -> None:
    """Write a JSONL with no sentinel framing."""
    record = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "narrative only, no sentinel"}],
        },
    }
    path.write_text(json.dumps(record) + "\n")


def _mk_two_layer_fallback_session(
    worktree: Path, csid: str | None = None, ticket_id: str = "892"
) -> Session:
    return _make_daemon_session(
        id="892-sess",
        name=f"client-a/auto-dev/{ticket_id}",
        worktree_path=worktree,
        surface_ref=_TWO_LAYER_SURFACE_REF,
        claude_session_id=csid,
        started_at=_TWO_LAYER_STARTED_AT,
    )


class TestParseAnySentinelFromTranscript:
    """Two-layer transcript search: csid-exact (Layer 1) then surface_ref (Layer 2).

    Regression for GitHub #892: a REVIEW worker that emits review_pending_approval
    and then spawns fanout subagents gets a new csid (V2) backfilled from the
    daemon roster.  The sentinel lives in the pre-resume V1 transcript; Layer 2
    must fall through to find it when V1 does not match the csid-exact path.
    """

    def test_v2_csid_no_sentinel_v1_surface_ref_has_sentinel_returns_v1(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Layer 2 fallthrough: csid transcript found but no sentinel; surface_ref
        transcript (distinct file) carries review_pending_approval → returned.

        Regression for #892: REVIEW worker emits sentinel in V1, then spawns
        subagents.  Backfill sets claude_session_id to V2 (resumed session).
        V2 transcript has no sentinel.  Layer 2 must find and return V1.
        """
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-892-layer2"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        # V2: csid transcript (distinct csid — does not match surface_ref glob)
        v2_csid = "v2-resumed-csid-892"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_no_sentinel_transcript(v2_path)

        # V1: surface_ref transcript (matches "surf1234*.jsonl" glob, has sentinel)
        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1original.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "review_pending_approval", "892")

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid)
        result = _parse_any_sentinel_from_transcript(sess)

        assert result is not None
        parsed, csid_stem = result
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "review_pending_approval"
        assert csid_stem == f"{_TWO_LAYER_SURFACE_REF}-v1original"

    def test_neither_transcript_has_sentinel_returns_none(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Both csid transcript and surface_ref transcript lack a sentinel → None."""
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-892-none"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v2_csid = "v2-no-sentinel-892"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_no_sentinel_transcript(v2_path)

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1-also-none.jsonl"
        _write_two_layer_no_sentinel_transcript(v1_path)

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid)
        result = _parse_any_sentinel_from_transcript(sess)

        assert result is None

    def test_csid_transcript_with_sentinel_wins_over_surface_ref(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Regression: when csid transcript has a sentinel, Layer 1 returns it
        immediately without consulting surface_ref (Layer 2 never fires)."""
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-892-layer1-wins"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        # csid transcript has sentinel (plan_pending_approval)
        v2_csid = "v2-has-sentinel-892"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_sentinel_transcript(v2_path, "plan_pending_approval", "892")

        # surface_ref transcript also has a sentinel (review_pending) — should NOT win
        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1-review.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "review_pending_approval", "892")

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid)
        result = _parse_any_sentinel_from_transcript(sess)

        assert result is not None
        parsed, csid_stem = result
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "plan_pending_approval"
        assert csid_stem == v2_csid

    def test_csid_absent_surface_ref_only_returns_sentinel(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """No csid set — existing csid=None path still works via Layer 2 only."""
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-892-no-csid"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-original.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "plan_pending_approval", "892")

        sess = _mk_two_layer_fallback_session(worktree, csid=None)
        result = _parse_any_sentinel_from_transcript(sess)

        assert result is not None
        parsed, csid_stem = result
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "plan_pending_approval"
        assert csid_stem == f"{_TWO_LAYER_SURFACE_REF}-original"


def _write_malformed_then_real_transcript(path: Path, ticket_id: str) -> None:
    """Transcript with a malformed block before the real terminal sentinel."""
    _write_raw_sentinel_transcript(
        path,
        [
            _MALFORMED_SENTINEL_BLOCK,
            _sentinel_frame(_make_terminal_payload("merge_gate_blocked", ticket_id)),
        ],
    )


class TestParseSentinelFromBlocksWarnedBlocks:
    """#1394: ``warned_blocks`` dedups the parse warning at the block-parse seam.

    Moved from ``tests/test_warned_blocks_dedup.py`` (#3454).
    """

    @staticmethod
    def _malformed_transcript(tmp_path: Path) -> Path:
        return _write_salvage_transcript(
            Path.home(),
            tmp_path / "wt-1394",
            "claude-1394",
            _shipped_salvage_payload(),
            extra_records=[_MALFORMED_SENTINEL_RECORD],
        )

    def test_parse_warning_is_deduped_across_calls_with_shared_set(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.reconcile._shared import _parse_sentinel_from_blocks

        path = self._malformed_transcript(tmp_path)
        warned: set[str] = set()
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            first = _parse_sentinel_from_blocks(path, warned_blocks=warned)
            second = _parse_sentinel_from_blocks(path, warned_blocks=warned)

        assert first is not None
        assert second is not None
        assert _malformed_parse_warning_count(caplog) == 1
        assert len(warned) == 1

    def test_parse_warning_repeats_without_shared_set(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.reconcile._shared import _parse_sentinel_from_blocks

        path = self._malformed_transcript(tmp_path)
        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            _parse_sentinel_from_blocks(path)
            _parse_sentinel_from_blocks(path)

        assert _malformed_parse_warning_count(caplog) == 2


class TestParseAnySentinelWarnedBlocks:
    """#1394: ``warned_blocks`` dedups the malformed-block warning at both layers."""

    def test_csid_exact_layer_warns_once_across_calls_with_shared_set(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-1394-layer1"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)
        csid = "csid-1394"
        _write_malformed_then_real_transcript(project_dir / f"{csid}.jsonl", "892")
        sess = _mk_two_layer_fallback_session(worktree, csid=csid)
        warned: set[str] = set()

        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            first = _parse_any_sentinel_from_transcript(sess, warned_blocks=warned)
            second = _parse_any_sentinel_from_transcript(sess, warned_blocks=warned)

        assert first is not None
        assert second is not None
        assert _malformed_parse_warning_count(caplog) == 1
        assert len(warned) == 1

    def test_surface_ref_fallback_layer_warns_once_across_calls_with_shared_set(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-1394-layer2"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)
        v2_csid = "v2-no-sentinel-1394"
        _write_two_layer_no_sentinel_transcript(project_dir / f"{v2_csid}.jsonl")
        _write_malformed_then_real_transcript(
            project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1original.jsonl", "892"
        )
        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid)
        warned: set[str] = set()

        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            first = _parse_any_sentinel_from_transcript(sess, warned_blocks=warned)
            second = _parse_any_sentinel_from_transcript(sess, warned_blocks=warned)

        assert first is not None
        assert second is not None
        assert _malformed_parse_warning_count(caplog) == 1
        assert len(warned) == 1

    def test_warnings_repeat_when_set_is_omitted(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.reconcile._shared import _parse_any_sentinel_from_transcript

        worktree = tmp_path / "wt-1394-none"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)
        csid = "csid-1394-none"
        _write_malformed_then_real_transcript(project_dir / f"{csid}.jsonl", "892")
        sess = _mk_two_layer_fallback_session(worktree, csid=csid)

        with caplog.at_level(logging.WARNING, logger="cw.auto_dev_result"):
            _parse_any_sentinel_from_transcript(sess)
            _parse_any_sentinel_from_transcript(sess)

        assert _malformed_parse_warning_count(caplog) > 1


class TestSalvageTerminalResultWarnedBlocks:
    """#1394: ``_salvage_terminal_result`` forwards ``warned_blocks`` by identity."""

    def test_forwards_the_same_set_object(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.reconcile._shared import _salvage_terminal_result

        seen: list[dict[str, object]] = []

        def _spy(_session: Session, **kwargs: object) -> None:
            seen.append(kwargs)

        monkeypatch.setattr(
            "cw.reconcile._shared._sentinels._parse_any_sentinel_from_transcript",
            _spy,
        )
        sess = _mk_two_layer_fallback_session(tmp_path / "wt-1394-salvage")
        warned: set[str] = set()

        assert _salvage_terminal_result(sess, warned_blocks=warned) is None

        assert len(seen) == 1
        assert seen[0]["warned_blocks"] is warned

    def test_default_forwards_none(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.reconcile._shared import _salvage_terminal_result

        seen: list[dict[str, object]] = []

        def _spy(_session: Session, **kwargs: object) -> None:
            seen.append(kwargs)

        monkeypatch.setattr(
            "cw.reconcile._shared._sentinels._parse_any_sentinel_from_transcript",
            _spy,
        )
        sess = _mk_two_layer_fallback_session(tmp_path / "wt-1394-salvage-none")

        assert _salvage_terminal_result(sess) is None

        assert len(seen) == 1
        assert seen[0]["warned_blocks"] is None


class TestSalvageTerminalResultTwoLayerFallback:
    """GitHub #1353 defect (a): _salvage_terminal_result must use the same
    two-layer transcript search as _parse_any_sentinel_from_transcript.

    Prior to the fix, _salvage_terminal_result called _locate_session_transcript
    (single lookup: csid-exact OR surface_ref-newest, no fallback between them)
    directly, so it missed a real terminal sentinel whenever the csid-exact
    transcript existed but was sentinel-less (or absent) and the sentinel
    actually lived in the surface_ref transcript. This mirrors the #892 fix
    already applied to _parse_any_sentinel_from_transcript.
    """

    def test_v2_csid_no_sentinel_v1_surface_ref_has_terminal_sentinel_returns_v1(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Regression for #1353: csid (V2) transcript exists but carries no
        sentinel; surface_ref (V1) transcript carries review_pending_approval.
        _salvage_terminal_result must fall through to Layer 2 and find it."""
        from cw.reconcile._shared import _salvage_terminal_result

        worktree = tmp_path / "wt-1353-layer2"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v2_csid = "v2-resumed-csid-1353"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_no_sentinel_transcript(v2_path)

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1original.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "review_pending_approval", "1353")

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid, ticket_id="1353")
        result = _salvage_terminal_result(sess)

        assert result is not None
        parsed, csid_stem = result
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "review_pending_approval"
        assert csid_stem == f"{_TWO_LAYER_SURFACE_REF}-v1original"

    def test_csid_transcript_with_terminal_sentinel_wins_over_surface_ref(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Layer 1 wins (unchanged behavior) — guards the delegation doesn't
        regress the already-working case."""
        from cw.reconcile._shared import _salvage_terminal_result

        worktree = tmp_path / "wt-1353-layer1-wins"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v2_csid = "v2-has-sentinel-1353"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_sentinel_transcript(v2_path, "merge_gate_blocked", "1353")

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1-review.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "review_pending_approval", "1353")

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid, ticket_id="1353")
        result = _salvage_terminal_result(sess)

        assert result is not None
        parsed, csid_stem = result
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "merge_gate_blocked"
        assert csid_stem == v2_csid

    def test_intermediate_status_in_fallback_transcript_still_excluded(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """csid transcript has no sentinel; surface_ref transcript carries
        stage_complete (INTERMEDIATE_ADVANCE_STATUSES, NOT SALVAGE_TERMINAL).
        _salvage_terminal_result's own status filter must still apply on top
        of the shared two-layer walk."""
        from cw.reconcile._shared import _salvage_terminal_result

        worktree = tmp_path / "wt-1353-intermediate"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v2_csid = "v2-no-sentinel-1353"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_no_sentinel_transcript(v2_path)

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-v1-stage-complete.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "stage_complete", "1353")

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid, ticket_id="1353")
        result = _salvage_terminal_result(sess)

        assert result is None

    def test_csid_absent_surface_ref_only_terminal_sentinel_found(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """No claude_session_id set, surface_ref-only transcript carries
        no_op. Layer-2-only path still works after delegation."""
        from cw.reconcile._shared import _salvage_terminal_result

        worktree = tmp_path / "wt-1353-no-csid"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-original.jsonl"
        _write_two_layer_sentinel_transcript(v1_path, "no_op", "1353")

        sess = _mk_two_layer_fallback_session(worktree, csid=None, ticket_id="1353")
        result = _salvage_terminal_result(sess)

        assert result is not None
        parsed, csid_stem = result
        assert isinstance(parsed, AutoDevResult)
        assert parsed.status == "no_op"
        assert csid_stem == f"{_TWO_LAYER_SURFACE_REF}-original"

    def test_neither_transcript_has_sentinel_returns_none(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Both transcripts empty of any sentinel framing -> None."""
        from cw.reconcile._shared import _salvage_terminal_result

        worktree = tmp_path / "wt-1353-neither"
        project_dir = claude_project_dir(worktree)
        project_dir.mkdir(parents=True)

        v2_csid = "v2-neither-1353"
        v2_path = project_dir / f"{v2_csid}.jsonl"
        _write_two_layer_no_sentinel_transcript(v2_path)

        v1_path = project_dir / f"{_TWO_LAYER_SURFACE_REF}-neither.jsonl"
        _write_two_layer_no_sentinel_transcript(v1_path)

        sess = _mk_two_layer_fallback_session(worktree, csid=v2_csid)
        result = _salvage_terminal_result(sess)

        assert result is None


# ---------------------------------------------------------------------------
# #1487 — salvaged sentinels get their self-reported scope verified against
# real git facts before any consumer sees them.
# ---------------------------------------------------------------------------


def _scope_guard_session(
    home: Path, worktree: Path, payload: dict[str, Any]
) -> Session:
    sess = _mk_headless_daemon_session(
        "scope-guard", worktree, datetime(2026, 1, 1, tzinfo=UTC)
    )
    sess.name = f"client-a/auto-dev/{payload['ticket_id']}"
    _write_salvage_transcript(
        home,
        worktree,
        "claude-uuid-scope",
        payload,
    )
    return sess


def _parse_unverified(sess: Session) -> AutoDevResult:
    from cw.reconcile._shared import _parse_any_sentinel_from_transcript

    parsed = _parse_any_sentinel_from_transcript(sess)
    assert parsed is not None
    result, _csid = parsed
    assert isinstance(result, AutoDevResult)
    return result


def _parse_scope_guard_sentinel(
    home: Path, worktree: Path, payload: dict[str, Any]
) -> AutoDevResult:
    """Capture the scope probe lock-free, then parse with the store (#2641)."""
    from cw.reconcile._shared import (
        _parse_any_sentinel_from_transcript,
        capture_scope_probe,
        new_scope_probes,
    )

    sess = _scope_guard_session(home, worktree, payload)
    probes = new_scope_probes()
    capture_scope_probe(probes, sess, _parse_unverified(sess))
    parsed = _parse_any_sentinel_from_transcript(sess, scope_probes=probes)
    assert parsed is not None
    result, _csid = parsed
    assert isinstance(result, AutoDevResult)
    return result


def test_salvaged_sentinel_scope_corrected_against_git_facts(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Any,
) -> None:
    """Inflated self-report from a stale merge-base → corrected to real numbers."""
    home = Path.home()
    worktree = _make_stale_base_repo(make_git_repo, "wt-scope-guard")

    result = _parse_scope_guard_sentinel(
        home, worktree, _inflate_scope(_stage_complete_payload())
    )

    assert result.scope.files == SCOPE_GUARD_FILES
    assert result.scope.lines_actual == SCOPE_GUARD_LINES
    # Untouched fields ride through unchanged.
    assert result.scope.lines_estimate == 60
    assert result.scope.tier == "small"
    assert result.status == "stage_complete"


def test_salvaged_sentinel_scope_honours_client_default_branch(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Any,
) -> None:
    """The measurement resolves the client's configured default_branch, not 'main'."""
    home = Path.home()
    worktree = _make_stale_base_repo(
        make_git_repo, "wt-scope-trunk", default_branch="trunk"
    )
    write_clients_yaml(
        ClientSpec("client-a", "/tmp/ws-scope-guard", default_branch="trunk")
    )

    result = _parse_scope_guard_sentinel(
        home, worktree, _inflate_scope(_stage_complete_payload())
    )

    assert result.scope.files == SCOPE_GUARD_FILES
    assert result.scope.lines_actual == SCOPE_GUARD_LINES


def test_salvaged_sentinel_scope_unknown_client_key_logs_warning(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A well-formed clients.yaml missing the session's client key now warns.

    Regression pin for #1487's fix loop: before the shared
    resolve_scope_guard_default_branch helper existed, the salvage scope check
    resolved this case via a silent dict.get() miss with no WARNING, diverging
    from the Stop-hook family's logged get_client()-raises path.
    """
    home = Path.home()
    worktree = _make_stale_base_repo(make_git_repo, "wt-scope-unknown-client")
    config_dir = tmp_config_dir / ".config" / "cw"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "clients.yaml").write_text(
        "clients:\n  some-other-client:\n    workspace_path: /tmp/ws-other\n"
    )

    with caplog.at_level(logging.WARNING, logger="cw.worktree"):
        result = _parse_scope_guard_sentinel(
            home, worktree, _inflate_scope(_stage_complete_payload())
        )

    assert result.scope.files == SCOPE_GUARD_FILES
    assert result.scope.lines_actual == SCOPE_GUARD_LINES
    assert "scope_verification_client_unresolved" in caplog.text
    assert "client=client-a" in caplog.text


def test_salvaged_sentinel_scope_unverifiable_worktree_left_alone(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Non-git worktree → measurement unavailable, self-report preserved."""
    home = Path.home()
    worktree = tmp_path / "wt-scope-nogit"
    worktree.mkdir()

    result = _parse_scope_guard_sentinel(
        home, worktree, _inflate_scope(_stage_complete_payload())
    )

    assert result.scope.files == 18
    assert result.scope.lines_actual == 1567


def test_salvaged_sentinel_scope_survives_unresolvable_client_config(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Any,
) -> None:
    """A broken clients.yaml must not lose the sentinel — fall back to 'main'.

    The lockless capture resolves default_branch via the shared
    cw.worktree.resolve_scope_guard_default_branch helper (#1487 fix loop,
    #2641), which calls cw.worktree._scope.load_effective_clients directly
    rather than the reconcile-cluster _deps indirection.
    """
    from cw.exceptions import CwError

    home = Path.home()
    worktree = _make_stale_base_repo(make_git_repo, "wt-scope-badcfg")

    def _boom() -> dict[str, ClientConfig]:
        msg = "clients.yaml is unreadable"
        raise CwError(msg)

    monkeypatch.setattr("cw.worktree._scope.load_effective_clients", _boom)

    result = _parse_scope_guard_sentinel(
        home, worktree, _inflate_scope(_stage_complete_payload())
    )

    assert result.scope.files == SCOPE_GUARD_FILES
    assert result.scope.lines_actual == SCOPE_GUARD_LINES


def test_parse_without_store_leaves_self_report_and_runs_no_git(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Default scope_probes=None: no verification, no git, no warning (#2641)."""
    home = Path.home()
    worktree = tmp_path / "wt-scope-nostore"
    worktree.mkdir()
    sess = _scope_guard_session(
        home, worktree, _inflate_scope(_stage_complete_payload())
    )

    def _boom(*_args: object, **_kwargs: object) -> object:
        msg = "the in-lock parse must not run git"
        raise AssertionError(msg)

    monkeypatch.setattr("cw.worktree._scope._run_git", _boom)
    # The branch probe runs its own subprocess.run, not _run_git (#2903).
    monkeypatch.setattr(_GIT_SUBPROCESS_RUN, _boom)

    with caplog.at_level(logging.WARNING):
        result = _parse_unverified(sess)

    assert result.scope.files == 18
    assert result.scope.lines_actual == 1567
    assert caplog.text == ""


def test_salvage_terminal_result_applies_prefetched_scope(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Any,
) -> None:
    """The salvage entry point forwards the store to the parse (#2641)."""
    from cw.reconcile._shared import (
        _salvage_terminal_result,
        capture_scope_probe,
        new_scope_probes,
    )

    home = Path.home()
    worktree = _make_stale_base_repo(make_git_repo, "wt-scope-salvage")
    payload = _inflate_scope(_shipped_salvage_payload("scope-guard"))
    sess = _scope_guard_session(home, worktree, payload)
    probes = new_scope_probes()
    capture_scope_probe(probes, sess, _parse_unverified(sess))

    salvaged = _salvage_terminal_result(sess, scope_probes=probes)

    assert salvaged is not None
    result, csid = salvaged
    assert csid == "fake-short-id-claude-uuid-scope"
    assert result.status == "shipped"
    assert result.scope.files == SCOPE_GUARD_FILES
    assert result.scope.lines_actual == SCOPE_GUARD_LINES


def test_salvage_terminal_result_miss_keeps_uncorrected_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty store is a miss: the sentinel survives, uncorrected (#2641)."""
    from cw.reconcile._shared import _salvage_terminal_result, new_scope_probes

    home = Path.home()
    worktree = _make_stale_base_repo(make_git_repo, "wt-scope-salvage-miss")
    payload = _inflate_scope(_shipped_salvage_payload("scope-guard"))
    sess = _scope_guard_session(home, worktree, payload)

    with caplog.at_level(logging.WARNING):
        salvaged = _salvage_terminal_result(sess, scope_probes=new_scope_probes())

    assert salvaged is not None
    result, csid = salvaged
    assert csid == "fake-short-id-claude-uuid-scope"
    assert result.scope.files == 18
    assert result.scope.lines_actual == 1567
    assert "salvaged_scope_probe_unavailable" in caplog.text
    assert "reason=missing" in caplog.text
