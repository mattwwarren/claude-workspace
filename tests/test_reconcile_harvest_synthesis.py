"""Unit tests for cw.reconcile.harvest_synthesis (#2565, #3995).

The harvest backend proof (a recorded ``aider`` handle survives only as an
opencode run proven from ``.cw/opencode.log``), the in-lock synthesis for an
unproven backend and an opencode failure, and the pinned logger name the moved
warnings keep. The aider git synthesis was removed with the local executor
(#3995).
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from cw.models import (
    LocalLivenessBackend,
    LocalLivenessHandle,
    Stage,
    TicketTask,
)
from cw.reconcile import harvest_synthesis
from cw.reconcile.harvest_synthesis import (
    _UNPROVEN_BACKEND_DETAILS,
    _resolve_harvest_backend,
    _synthesize_harvest_sentinel,
)
from tests._opencode_helpers import write_opencode_log
from tests._reconcile_helpers import _mk_local_session

_SID = "ses-2565"
_BRANCH = "main"
_HANDLE = LocalLivenessHandle(pid=2_000_000_000, start_time_ns=123)
_LOCAL_LOGGER = "cw.reconcile.local"
_BREADCRUMB_CAP = 200


def _touch_log(worktree: Path, name: str) -> None:
    """Leave an empty ``.cw/<name>`` launch log, as a real launch does."""
    log = worktree / ".cw" / name
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("", encoding="utf-8")


def _row(stage: Stage) -> TicketTask:
    return TicketTask(ticket_id="T-HARVEST", client="client-a", stage=stage)


# ---------------------------------------------------------------------------
# _resolve_harvest_backend: the rule table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ["opencode", "codex"])
@pytest.mark.parametrize("logs", [(), ("aider.log",), ("opencode.log",)])
def test_recorded_opencode_and_codex_pass_through_unchanged(
    backend: LocalLivenessBackend,
    logs: tuple[str, ...],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name in logs:
        _touch_log(tmp_path, name)
    sess = _mk_local_session("s-pass", tmp_path, _HANDLE)

    with caplog.at_level(logging.WARNING):
        assert _resolve_harvest_backend(backend, sess, _row(Stage.IMPL), tmp_path) == (
            backend
        )

    assert caplog.records == []


@pytest.mark.parametrize("stage", list(Stage))
def test_recorded_aider_with_only_opencode_log_proves_opencode_once(
    stage: Stage, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_opencode_log(tmp_path, [])
    sess = _mk_local_session("s-oc", tmp_path, _HANDLE)
    sess.stage = stage

    with caplog.at_level(logging.WARNING):
        resolved = _resolve_harvest_backend("aider", sess, _row(stage), tmp_path)

    assert resolved == "opencode"
    [warning] = [
        r for r in caplog.records if "harvest_backend_overridden" in r.getMessage()
    ]
    assert warning.name == _LOCAL_LOGGER
    assert "recorded=aider effective=opencode" in warning.getMessage()


@pytest.mark.parametrize("stage", list(Stage))
@pytest.mark.parametrize(
    "logs",
    [(), ("aider.log",), ("aider.log", "opencode.log")],
    ids=["neither", "only-aider-log", "both-logs"],
)
def test_recorded_aider_everything_else_is_unproven(
    logs: tuple[str, ...],
    stage: Stage,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name in logs:
        _touch_log(tmp_path, name)
    sess = _mk_local_session("s-unproven", tmp_path, _HANDLE)
    sess.stage = stage

    with caplog.at_level(logging.WARNING):
        resolved = _resolve_harvest_backend("aider", sess, _row(stage), tmp_path)

    assert resolved is None
    assert caplog.records == []


def test_probe_oserror_reads_as_an_absent_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable launch log is absent, so an opencode-only run is unproven."""
    write_opencode_log(tmp_path, [])
    sess = _mk_local_session("s-oserror", tmp_path, _HANDLE)

    def _boom(self: Path) -> bool:
        msg = "permission denied"
        raise PermissionError(msg)

    monkeypatch.setattr(Path, "exists", _boom)

    assert _resolve_harvest_backend("aider", sess, _row(Stage.IMPL), tmp_path) is None


# ---------------------------------------------------------------------------
# _synthesize_harvest_sentinel: an unproven backend and an opencode failure park
# ---------------------------------------------------------------------------


def test_unproven_backend_parks_unexpected_error_at_the_row_entry_marker(
    tmp_path: Path,
) -> None:
    task = _row(Stage.REVIEW)

    result = _synthesize_harvest_sentinel(tmp_path, task, _BRANCH, _SID, None)

    assert result.status == "blocked"
    assert result.stage_reached == "stage3_review"
    assert result.blocker is not None
    assert result.blocker.reason == "unexpected_error"
    assert result.blocker.stage == "stage3_review"
    assert result.blocker.details == _UNPROVEN_BACKEND_DETAILS


def test_unproven_details_fit_the_breadcrumb_cap_and_name_the_removal() -> None:
    assert len(_UNPROVEN_BACKEND_DETAILS) <= _BREADCRUMB_CAP
    assert "aider" in _UNPROVEN_BACKEND_DETAILS
    assert "#3995" in _UNPROVEN_BACKEND_DETAILS


def test_opencode_backend_synthesizes_from_the_opencode_log(tmp_path: Path) -> None:
    task = _row(Stage.IMPL)
    sentinel = object()

    with patch.object(
        harvest_synthesis, "synthesize_opencode_result", return_value=sentinel
    ) as synth:
        result = _synthesize_harvest_sentinel(tmp_path, task, _BRANCH, _SID, "opencode")

    assert result is sentinel
    synth.assert_called_once_with(task=task, worktree=tmp_path, session_id=_SID)


def test_opencode_oserror_parks_at_the_row_stage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    task = _row(Stage.REVIEW)

    with (
        caplog.at_level(logging.WARNING),
        patch.object(
            harvest_synthesis,
            "synthesize_opencode_result",
            side_effect=OSError("log vanished"),
        ),
    ):
        result = _synthesize_harvest_sentinel(tmp_path, task, _BRANCH, _SID, "opencode")

    assert result.status == "blocked"
    assert result.stage_reached == "stage3_review"
    assert result.blocker is not None
    assert result.blocker.reason == "unexpected_error"
    [warning] = [
        r for r in caplog.records if "harvest_synthesis_failed" in r.getMessage()
    ]
    assert warning.exc_info is not None
    assert warning.name == _LOCAL_LOGGER


def test_opencode_non_oserror_failure_propagates(tmp_path: Path) -> None:
    """Only ``OSError`` is evidence of a vanished log; anything else is a bug."""
    with (
        patch.object(
            harvest_synthesis,
            "synthesize_opencode_result",
            side_effect=ValueError("bug"),
        ),
        pytest.raises(ValueError, match="bug"),
    ):
        _synthesize_harvest_sentinel(
            tmp_path, _row(Stage.IMPL), _BRANCH, _SID, "opencode"
        )


def test_harvest_synthesis_logs_under_the_pinned_local_logger_name() -> None:
    """The moved warnings keep the logger name operators filter on (#2565)."""
    assert harvest_synthesis._LOGGER_NAME == _LOCAL_LOGGER
