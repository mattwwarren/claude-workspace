"""Tests for cw.doctor — environment preflight checks."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.doctor import (
    CheckResult,
    DoctorReport,
    WedgeFinding,
    _check_attention_state_census,
    _check_review_recipe_liveness,
    format_report,
    run_doctor,
)
from tests import _git_sandbox
from tests._clients_yaml import ClientSpec, review_backend_clients, write_clients_yaml
from tests._invalid_utf8 import INVALID_UTF8
from tests._reconcile_helpers import (
    _API_ERROR_TEXT,
    _api_error_then_cost_state_records,
    _install_fake_daemon_roster,
    _stamp_transcript_age,
    _write_agent_spawn_stamp,
    _write_fake_roster,
    _write_transcript_records,
    ms_of,
)
from tests._shared.lock_helpers import _seed_lock_holds
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_tick_summary,
    _make_ticket_task,
    _seed_sessions,
    _usage,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.models import (
        ClientConfig,
        CwState,
        DevQueueStore,
        Session,
        SessionPurpose,
        TicketTask,
    )
    from cw.native_daemon import FakeNativeDaemonClient


def _stub_claude_version_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub _check_claude_version to return ok=True.

    The real check runs ``claude --version``, which is not on the GH Actions
    runners. Healthy-path tests that assert ``report.ok`` (no failing checks)
    must neutralise the binary lookup; other tests covering this check
    directly remain in :class:`TestCheckClaudeVersionDirect`.
    """
    monkeypatch.setattr(
        "cw.doctor.core._check_claude_version",
        lambda: CheckResult("claude-version", ok=True, detail="2.1.139 (stubbed)"),
    )
    # The codex-capability check runs ``codex --version``, absent on GH Actions
    # runners; neutralise it the same way so healthy-path report.ok holds.
    monkeypatch.setattr(
        "cw.doctor.core._check_codex_capability",
        lambda: CheckResult("codex-capability", ok=True, detail="0.144.5 (stubbed)"),
    )


def _seed_user_level_stop_hook(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point user_level_hooks._CLAUDE_HOME at a tmp home carrying a cw Stop hook.

    #2226: the check reads ``~/.claude/settings{,.local}.json`` directly, so a
    seeded hit needs its own module-level patch on top of the autouse
    tmp_config_dir isolation.
    """
    claude_home = tmp_path / "seeded-claude"
    claude_home.mkdir(parents=True, exist_ok=True)
    (claude_home / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "",
                            "hooks": [{"type": "command", "command": "cw signal-stop"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "cw.doctor.user_level_hooks._CLAUDE_HOME", claude_home, raising=True
    )
    return claude_home


class TestRunDoctorHealthy:
    """run_doctor returns a healthy report."""

    def test_report_includes_version(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        assert report.version

    def test_report_ok_on_healthy_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        assert report.ok


class TestFormatReport:
    def test_render_contains_ok_and_fail_markers(self) -> None:
        report = DoctorReport(
            version="0.0.0",
            checks=[CheckResult("check-fail", ok=False, detail="broken")],
        )
        rendered = format_report(report)
        assert "FAIL" in rendered
        assert "status: problems detected" in rendered

    def test_healthy_report_ends_with_healthy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        rendered = format_report(report)
        assert "status: healthy" in rendered


class TestDoctorCli:
    def test_cli_exit_zero_on_healthy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(main, ["doctor"])
        assert result.exit_code == 0
        assert "status: healthy" in result.output

    def test_cli_exit_nonzero_on_failure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        # Simulate a failing check by stubbing run_doctor to return a failing report.
        monkeypatch.setattr(
            "cw.cli.maintenance.run_doctor",
            lambda **_kwargs: DoctorReport(
                version="0.0.0",
                checks=[CheckResult("check-fail", ok=False, detail="broken")],
            ),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["doctor"])
        assert result.exit_code != 0
        assert "FAIL" in result.output


def test_run_doctor_reap_flag_reconciles_and_reports(
    tmp_config_dir: Path,
    sample_client: ClientConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_doctor(reap=True) invokes reconcile and reports reaped sessions."""
    from datetime import UTC
    from datetime import datetime as _dt

    from cw.config import load_state, save_state
    from cw.doctor import run_doctor
    from cw.models import CwState, Session, SessionPurpose, SessionStatus

    save_state(
        CwState(
            sessions=[
                Session(
                    id="phantom",
                    name="client-a/impl",
                    client="client-a",
                    purpose=SessionPurpose.IMPL,
                    status=SessionStatus.ACTIVE,
                    workspace_path=sample_client.workspace_path,
                    surface_ref="gone",
                    # Older than SPAWN_GRACE_SECONDS — phantom-eligible.
                    started_at=_dt(2026, 4, 19, tzinfo=UTC),
                ),
            ]
        )
    )

    # Non-empty live set bypasses reconcile's outage guard; "gone" still
    # isn't live so phantom is still reaped.
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    from cw.models import OrchestratorConfig, ReapPolicy

    monkeypatch.setattr(
        "cw.reconcile.core.load_orchestrator_config",
        lambda: OrchestratorConfig(reap_policy=ReapPolicy.AUTO),
    )

    report = run_doctor(reap=True)
    reap_checks = [c for c in report.checks if c.name == "reconciliation"]
    assert len(reap_checks) == 1
    assert reap_checks[0].ok is True
    detail = reap_checks[0].detail
    assert "phantom" in detail or "client-a/impl" in detail

    reloaded = load_state()
    phantom = reloaded.find_by_name_or_id("phantom")
    assert phantom is not None
    assert phantom.status == SessionStatus.COMPLETED


def test_cw_doctor_cli_reap_flag(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI `cw doctor --reap` forwards the flag."""
    from click.testing import CliRunner

    from cw.cli import main

    # Stub the claude-version check so it passes without the real binary.
    _stub_claude_version_ok(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(main, ["doctor", "--reap"])
    assert result.exit_code == 0
    assert "reconciliation" in result.output


_WEDGE_REAP_FAILURE = CheckResult(
    "wedge-reap",
    ok=False,
    detail="NOT reaped: phantom-1; sessions lock held",
)


@pytest.mark.parametrize("as_json", [False, True])
def test_cw_doctor_cli_reap_timeout_reports_failing_check(
    monkeypatch: pytest.MonkeyPatch,
    as_json: bool,
) -> None:
    """A reported reap timeout renders in the full report and exits 1 (#2504)."""
    report = DoctorReport(version="0.0.0", checks=[_WEDGE_REAP_FAILURE])
    monkeypatch.setattr("cw.cli.maintenance.run_doctor", lambda **_kwargs: report)

    args = ["doctor", "--reap", *(["--json"] if as_json else [])]
    result = CliRunner().invoke(main, args)

    assert result.exit_code == 1
    if as_json:
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert {
            "name": "wedge-reap",
            "ok": False,
            "warn": False,
            "detail": "NOT reaped: phantom-1; sessions lock held",
        } in payload["checks"]
    else:
        assert "[FAIL] wedge-reap" in result.output


def test_run_doctor_reap_appends_the_wedge_reap_failure(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_doctor(reap=True) puts the reap's failing check on the report (#2504)."""
    from cw.config import save_state
    from cw.models import CwState

    save_state(CwState(sessions=[]))
    _stub_claude_version_ok(monkeypatch)
    finding = WedgeFinding(
        wedge_class="wedge/task-running-no-session",
        session_id=None,
        ticket_id="TST-C2",
        recipe="fix",
        state_file="",
    )
    monkeypatch.setattr(
        "cw.doctor.core._collect_wedge_findings", lambda *_a, **_k: [finding]
    )
    monkeypatch.setattr(
        "cw.doctor.core._reap_wedge_findings", lambda *_a, **_k: _WEDGE_REAP_FAILURE
    )
    monkeypatch.setattr(
        "cw.doctor.core._check_reconcile",
        lambda: CheckResult("reconciliation", ok=True, detail="no phantoms"),
    )

    report = run_doctor(reap=True)

    assert _WEDGE_REAP_FAILURE in report.checks
    assert report.ok is False


# ---------------------------------------------------------------------------
# Linkage drift detection tests
# ---------------------------------------------------------------------------


class TestCheckLinkageHealthy:
    """Healthy states produce ok=True for all linkage check results."""

    def test_empty_state_all_linkage_ok(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """No sessions → no drift, all three linkage checks pass."""
        from cw.config import save_state
        from cw.models import CwState

        save_state(CwState(sessions=[]))
        report = run_doctor()
        linkage_checks = [c for c in report.checks if c.name.startswith("linkage/")]
        assert len(linkage_checks) == 3
        assert all(c.ok for c in linkage_checks)

    def test_sessions_without_linkage_all_ok(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Sessions with no parent/worker fields → all linkage checks pass."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="sess-a",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                    ),
                    Session(
                        id="sess-b",
                        name="client/idea",
                        client="client",
                        purpose=SessionPurpose.IDEA,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                    ),
                ]
            )
        )
        report = run_doctor()
        linkage_checks = [c for c in report.checks if c.name.startswith("linkage/")]
        assert len(linkage_checks) == 3
        assert all(c.ok for c in linkage_checks)

    def test_valid_bidirectional_linkage_all_ok(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Orchestrator + workers with consistent bidirectional refs → all pass."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-1",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        worker_session_ids=["worker-1", "worker-2"],
                    ),
                    Session(
                        id="worker-1",
                        name="client/worker-1",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="orch-1",
                    ),
                    Session(
                        id="worker-2",
                        name="client/worker-2",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="orch-1",
                    ),
                ]
            )
        )
        report = run_doctor()
        linkage_checks = [c for c in report.checks if c.name.startswith("linkage/")]
        assert len(linkage_checks) == 3
        assert all(c.ok for c in linkage_checks)


class TestCheckLinkageDanglingWorker:
    """Dangling worker: orchestrator lists a worker ID not in state."""

    def test_dangling_worker_flagged_with_remediation_hint(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Single dangling worker: flag both IDs and surface remediation hint."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-1",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        worker_session_ids=["worker-gone"],
                    ),
                ]
            )
        )
        report = run_doctor()
        dw = next(c for c in report.checks if c.name == "linkage/dangling-worker")
        assert not dw.ok
        assert "orch-1" in dw.detail
        assert "worker-gone" in dw.detail
        # Remediation hint is included alongside the IDs.
        assert "remove" in dw.detail.lower() or "worker_session_ids" in dw.detail

    def test_multiple_dangling_workers_all_listed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Each missing worker ID appears in detail; the join doesn't drop entries."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-multi",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        worker_session_ids=["gone-a", "gone-b", "gone-c"],
                    ),
                ]
            )
        )
        report = run_doctor()
        dw = next(c for c in report.checks if c.name == "linkage/dangling-worker")
        assert not dw.ok
        assert "orch-multi" in dw.detail
        assert "gone-a" in dw.detail
        assert "gone-b" in dw.detail
        assert "gone-c" in dw.detail


class TestCheckLinkageDanglingParent:
    """Dangling parent: worker's parent_session_id is not in state."""

    def test_dangling_parent_flagged_with_remediation_hint(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Single dangling parent: flag both IDs and surface remediation hint."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="worker-orphan",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="orch-gone",
                    ),
                ]
            )
        )
        report = run_doctor()
        dp = next(c for c in report.checks if c.name == "linkage/dangling-parent")
        assert not dp.ok
        assert "worker-orphan" in dp.detail
        assert "orch-gone" in dp.detail
        # Remediation hint is included alongside the IDs.
        hint_words = {"parent_session_id", "restore", "clear"}
        assert any(w in dp.detail for w in hint_words)

    def test_multiple_dangling_parents_all_listed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Each worker referencing a missing parent appears in detail."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="worker-a",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="ghost-1",
                    ),
                    Session(
                        id="worker-b",
                        name="client/idea",
                        client="client",
                        purpose=SessionPurpose.IDEA,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="ghost-2",
                    ),
                ]
            )
        )
        report = run_doctor()
        dp = next(c for c in report.checks if c.name == "linkage/dangling-parent")
        assert not dp.ok
        assert "worker-a" in dp.detail
        assert "worker-b" in dp.detail
        assert "ghost-1" in dp.detail
        assert "ghost-2" in dp.detail


class TestCheckLinkageAsymmetric:
    """Asymmetric linkage: one side has the reference, other side doesn't."""

    def test_forward_only_asymmetry_flagged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Orchestrator lists worker, but worker has no parent_session_id."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-f",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        worker_session_ids=["worker-f"],
                    ),
                    Session(
                        id="worker-f",
                        name="client/worker-f",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        # parent_session_id deliberately absent
                    ),
                ]
            )
        )
        report = run_doctor()
        asym = next(c for c in report.checks if c.name == "linkage/asymmetric")
        assert not asym.ok
        assert "orch-f" in asym.detail
        assert "worker-f" in asym.detail

    def test_forward_only_wrong_parent_flagged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Orchestrator lists worker, but worker points at a different parent."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-a",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        worker_session_ids=["worker-q"],
                    ),
                    Session(
                        id="orch-b",
                        name="client/idea",
                        client="client",
                        purpose=SessionPurpose.IDEA,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                    ),
                    Session(
                        id="worker-q",
                        name="client/worker-q",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="orch-b",  # points at wrong orchestrator
                    ),
                ]
            )
        )
        report = run_doctor()
        asym = next(c for c in report.checks if c.name == "linkage/asymmetric")
        assert not asym.ok
        assert "orch-a" in asym.detail
        assert "worker-q" in asym.detail

    def test_reverse_only_asymmetry_flagged(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Worker claims parent, but parent's worker_session_ids omits the worker."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-r",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        # worker_session_ids deliberately empty
                    ),
                    Session(
                        id="worker-r",
                        name="client/worker-r",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        parent_session_id="orch-r",
                    ),
                ]
            )
        )
        report = run_doctor()
        asym = next(c for c in report.checks if c.name == "linkage/asymmetric")
        assert not asym.ok
        assert "worker-r" in asym.detail
        assert "orch-r" in asym.detail


class TestCheckLinkageIndependence:
    """Linkage checks are independent of other doctor sections."""

    def test_linkage_skipped_when_state_load_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """If state.json is corrupt, linkage checks are skipped (not crashed)."""
        from cw.config import state_file

        # Write corrupt JSON to the state file
        state_file().parent.mkdir(parents=True, exist_ok=True)
        state_file().write_text("{not valid json}")

        # Doctor should not raise; linkage section simply absent
        report = run_doctor()
        linkage_checks = [c for c in report.checks if c.name.startswith("linkage/")]
        assert linkage_checks == []

    def test_drift_does_not_affect_other_checks(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        sample_client: ClientConfig,
    ) -> None:
        """Dangling worker drift only fails the linkage check, not unrelated ones."""
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        _stub_claude_version_ok(monkeypatch)
        save_state(
            CwState(
                sessions=[
                    Session(
                        id="orch-iso",
                        name="client/impl",
                        client="client",
                        purpose=SessionPurpose.IMPL,
                        status=SessionStatus.ACTIVE,
                        workspace_path=sample_client.workspace_path,
                        worker_session_ids=["missing-worker"],
                    ),
                ]
            )
        )
        report = run_doctor()
        # The non-linkage checks (backend, config, state, dev-queue) are still ok
        non_linkage = [c for c in report.checks if not c.name.startswith("linkage/")]
        assert all(c.ok for c in non_linkage)
        # Linkage dangling-worker is not ok
        dw = next(c for c in report.checks if c.name == "linkage/dangling-worker")
        assert not dw.ok


# ---------------------------------------------------------------------------
# Direct unit tests for _check_linkage (no run_doctor / state-file roundtrip)
# ---------------------------------------------------------------------------


def _mk_session(
    sid: str,
    workspace_path: Path,
    *,
    parent_session_id: str | None = None,
    worker_session_ids: list[str] | None = None,
) -> Session:
    """Build a minimal Session for linkage testing."""
    from cw.models import SessionOrigin

    return _make_daemon_session(
        id=sid,
        name=f"client/{sid}",
        client="client",
        origin=SessionOrigin.USER,
        workspace_path=workspace_path,
        surface_ref=None,
        worktree_path=None,
        started_at=datetime.now(UTC),
        parent_session_id=parent_session_id,
        worker_session_ids=worker_session_ids or [],
    )


class TestCheckLinkageDirect:
    """Direct tests of _check_linkage(state) — bypass state-file roundtrip."""

    def test_empty_state_returns_three_ok_results(self) -> None:
        """Empty state produces three named ok results."""
        from cw.doctor import _check_linkage
        from cw.models import CwState

        results = _check_linkage(CwState(sessions=[]))
        assert len(results) == 3
        assert all(r.ok for r in results)
        assert {r.name for r in results} == {
            "linkage/dangling-worker",
            "linkage/dangling-parent",
            "linkage/asymmetric",
        }

    def test_clean_bidirectional_linkage_passes(self, tmp_path: Path) -> None:
        """Orchestrator and worker referencing each other produce all-ok."""
        from cw.doctor import _check_linkage
        from cw.models import CwState

        state = CwState(
            sessions=[
                _mk_session("orch", tmp_path, worker_session_ids=["w1"]),
                _mk_session("w1", tmp_path, parent_session_id="orch"),
            ]
        )
        results = _check_linkage(state)
        assert all(r.ok for r in results)

    def test_dangling_worker_detected(self, tmp_path: Path) -> None:
        from cw.doctor import _check_linkage
        from cw.models import CwState

        state = CwState(
            sessions=[
                _mk_session("orch", tmp_path, worker_session_ids=["ghost"]),
            ]
        )
        results = {r.name: r for r in _check_linkage(state)}
        dw = results["linkage/dangling-worker"]
        assert not dw.ok
        assert "orch" in dw.detail
        assert "ghost" in dw.detail
        # Other two checks remain clean — drift is isolated to dangling-worker.
        # asymmetric stays ok because the forward check skips ghost workers
        # via `session_by_id.get(wid)` returning None (no session to inspect
        # for back-reference), so the missing-back-reference path never fires.
        assert results["linkage/dangling-parent"].ok
        assert results["linkage/asymmetric"].ok

    def test_dangling_parent_detected(self, tmp_path: Path) -> None:
        from cw.doctor import _check_linkage
        from cw.models import CwState

        state = CwState(
            sessions=[
                _mk_session("worker", tmp_path, parent_session_id="ghost-parent"),
            ]
        )
        results = {r.name: r for r in _check_linkage(state)}
        dp = results["linkage/dangling-parent"]
        assert not dp.ok
        assert "worker" in dp.detail
        assert "ghost-parent" in dp.detail
        assert results["linkage/dangling-worker"].ok
        assert results["linkage/asymmetric"].ok

    def test_multiple_danglers_all_listed(self, tmp_path: Path) -> None:
        """Mixed drift: multiple dangling workers and parents in one state."""
        from cw.doctor import _check_linkage
        from cw.models import CwState

        state = CwState(
            sessions=[
                _mk_session("orch", tmp_path, worker_session_ids=["gone-1", "gone-2"]),
                _mk_session("worker-a", tmp_path, parent_session_id="ghost-a"),
                _mk_session("worker-b", tmp_path, parent_session_id="ghost-b"),
            ]
        )
        results = {r.name: r for r in _check_linkage(state)}
        dw = results["linkage/dangling-worker"]
        dp = results["linkage/dangling-parent"]
        assert not dw.ok
        assert "gone-1" in dw.detail
        assert "gone-2" in dw.detail
        assert not dp.ok
        assert "ghost-a" in dp.detail
        assert "ghost-b" in dp.detail
        assert "worker-a" in dp.detail
        assert "worker-b" in dp.detail


# ---------------------------------------------------------------------------
# doctor --reap reverts completed-silent dev-queue tasks
# ---------------------------------------------------------------------------


def test_doctor_reap_reverts_completed_silent_dev_queue_task(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cw doctor --reap reverts a RUNNING task whose DAEMON COMPLETED session exists."""
    from datetime import UTC, datetime
    from pathlib import Path

    from click.testing import CliRunner

    from cw.cli import main
    from cw.config import save_state
    from cw.dev_queue import load_dev_queue, save_dev_queue
    from cw.models import (
        ClientConfig,
        CwState,
        DevQueueStore,
        QueueItemStatus,
        Session,
        SessionOrigin,
        SessionPurpose,
        SessionStatus,
        TicketTask,
    )

    _stub_claude_version_ok(monkeypatch)

    comp_session = Session(
        id="comp-doctor-1",
        name="client-a/auto-dev/TKT-DR1",
        client="client-a",
        purpose=SessionPurpose.IMPL,
        origin=SessionOrigin.DAEMON,
        status=SessionStatus.COMPLETED,
        workspace_path=ClientConfig(
            name="client-a", workspace_path=Path("/tmp/ws")
        ).workspace_path,
        surface_ref=None,
        started_at=datetime(2026, 4, 19, tzinfo=UTC),
    )
    save_state(CwState(sessions=[comp_session]))

    task = TicketTask(
        ticket_id="TKT-DR1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="comp-doctor-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    runner = CliRunner()
    result = runner.invoke(main, ["doctor", "--reap"])
    assert result.exit_code == 0, result.output
    assert "reconciliation" in result.output
    # Task may be reverted by the wedge reap (wedge/task-running-completed-session)
    # before reconcile runs, or by reconcile's revert_completed_silent_tasks sweep.
    # Either way the task must end up PENDING.
    reverted_by_wedge = "task-running-completed-session" in result.output
    reverted_by_reconcile = "reverted 1 ticket(s)" in result.output
    assert reverted_by_wedge or reverted_by_reconcile, result.output

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "TKT-DR1")
    assert t.status == QueueItemStatus.PENDING
    assert t.session_id is None


# ---------------------------------------------------------------------------
# New checks: bypass-disclaimer, claude-version, daemon-reachable
# ---------------------------------------------------------------------------


def _make_fake_run_version(stdout: str = "2.1.150 (Claude Code)\n") -> object:
    """Return a subprocess.run replacement that succeeds for --version."""

    class _FakeCompleted:
        def __init__(self) -> None:
            self.stdout = stdout
            self.stderr = ""
            self.returncode = 0

    def fake_run(args: list[str], **_kwargs: object) -> _FakeCompleted:
        return _FakeCompleted()

    return fake_run


class TestRunDoctor10Checks:
    """Tests for bypass-disclaimer, claude-version, and daemon-reachable checks."""

    def _monkeypatch_paths(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        settings_content: str | None = None,
        roster_content: str | None = None,
        fake_run: object | None = None,
    ) -> tuple[Path, Path]:
        """Set up isolated path monkeypatches for new doctor checks.

        Returns (settings_path, roster_path) for further manipulation.
        """
        settings_path = tmp_path / ".claude" / "settings.json"
        roster_path = tmp_path / ".claude" / "daemon" / "roster.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        roster_path.parent.mkdir(parents=True, exist_ok=True)

        if settings_content is not None:
            settings_path.write_text(settings_content)
        if roster_content is not None:
            roster_path.write_text(roster_content)

        monkeypatch.setattr("cw.doctor.versions._CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        if fake_run is not None:
            monkeypatch.setattr("cw.doctor.versions._sp.run", fake_run)
        else:
            monkeypatch.setattr(
                "cw.doctor.versions._sp.run",
                _make_fake_run_version(),
            )
        return settings_path, roster_path

    def test_all_three_checks_present(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """run_doctor() includes bypass-disclaimer, claude-version, daemon-reachable."""
        settings_path = tmp_config_dir / ".claude" / "settings.json"
        roster_path = tmp_config_dir / ".claude" / "daemon" / "roster.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        roster_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(
            json.dumps({"skipDangerousModePermissionPrompt": True})
        )
        roster_path.write_text(json.dumps({"supervisorPid": 12345, "workers": {}}))

        monkeypatch.setattr("cw.doctor.versions._CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)
        monkeypatch.setattr("cw.doctor.versions._sp.run", _make_fake_run_version())
        monkeypatch.setattr("cw.doctor.versions.check_ssh_key_available", lambda: True)

        report = run_doctor()
        names = {c.name for c in report.checks}
        assert "bypass-disclaimer" in names
        assert "claude-version" in names
        assert "daemon-reachable" in names
        assert "ssh-key-loaded" in names

    def test_bypass_disclaimer_warns_when_not_accepted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """settings.json with {} → bypass-disclaimer is ok=True warn=True."""
        self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({}),
            roster_content=json.dumps({"supervisorPid": 12345}),
        )
        report = run_doctor()
        check = next(c for c in report.checks if c.name == "bypass-disclaimer")
        assert check.ok is True
        assert check.warn is True

    def test_bypass_disclaimer_ok_when_accepted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """settings.json with flag set → bypass-disclaimer ok=True warn=False."""
        self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({"skipDangerousModePermissionPrompt": True}),
            roster_content=json.dumps({"supervisorPid": 12345}),
        )
        report = run_doctor()
        check = next(c for c in report.checks if c.name == "bypass-disclaimer")
        assert check.ok is True
        assert check.warn is False

    @pytest.mark.parametrize(
        ("payload", "reason"),
        [
            (b'{"k": "\xff\xfe\x80"}', "invalid UTF-8"),
            (b"{{{ nope", "malformed JSON"),
            (b'["not", "an", "object"]', "not a JSON object"),
        ],
    )
    def test_run_doctor_survives_unreadable_user_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        payload: bytes,
        reason: str,
    ) -> None:
        """A broken ~/.claude/settings.json must not crash run_doctor (#2226).

        Both user-settings readers (bypass-disclaimer and stop-hook-scope) see
        this file. The crash predated #2226 (bypass-disclaimer never caught
        UnicodeDecodeError/OSError or a non-object top level) and was surfaced
        by it: on a genuinely broken install the diagnostic died before
        printing anything. Every other check must still report.
        """
        settings_path, _ = self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({"skipDangerousModePermissionPrompt": True}),
            roster_content=json.dumps({"supervisorPid": 12345}),
        )
        healthy_names = [c.name for c in run_doctor().checks]

        settings_path.write_bytes(payload)
        report = run_doctor()

        assert [c.name for c in report.checks] == healthy_names
        by_name = {c.name: c for c in report.checks}
        for name in ("bypass-disclaimer", "stop-hook-scope"):
            assert by_name[name].ok is True
            assert by_name[name].warn is True
            assert str(settings_path) in by_name[name].detail
            assert reason in by_name[name].detail

    def test_run_doctor_survives_settings_path_that_is_a_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """An OSError other than FileNotFoundError is a WARN, not a crash."""
        settings_path, _ = self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            roster_content=json.dumps({"supervisorPid": 12345}),
        )
        settings_path.mkdir()

        report = run_doctor()

        by_name = {c.name: c for c in report.checks}
        for name in ("bypass-disclaimer", "stop-hook-scope"):
            assert by_name[name].warn is True
            assert "unreadable: IsADirectoryError" in by_name[name].detail
        assert "daemon-reachable" in by_name

    def test_run_doctor_missing_settings_file_stays_quiet_for_hook_scope(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """A missing file is the ordinary case: bypass says so, hook scope is silent."""
        settings_path, _ = self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            roster_content=json.dumps({"supervisorPid": 12345}),
        )
        assert not settings_path.exists()

        report = run_doctor()

        by_name = {c.name: c for c in report.checks}
        assert "not found" in by_name["bypass-disclaimer"].detail
        assert by_name["stop-hook-scope"].warn is False

    def test_doctor_json_exits_zero_with_unreadable_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """`cw doctor --json` on a broken settings file reports and exits 0."""
        settings_path, _ = self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            roster_content=json.dumps({"supervisorPid": 12345}),
        )
        settings_path.write_bytes(b"\xff\xfe")
        _stub_claude_version_ok(monkeypatch)

        result = CliRunner().invoke(main, ["doctor", "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.output)
        names = {c["name"] for c in payload["checks"]}
        assert {"bypass-disclaimer", "stop-hook-scope", "daemon-reachable"} <= names

    def test_daemon_reachable_warns_when_roster_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """No roster file → daemon-reachable is ok=True warn=True."""
        # Provide settings so bypass-disclaimer doesn't interfere
        self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({"skipDangerousModePermissionPrompt": True}),
            # no roster_content — file won't exist
        )
        report = run_doctor()
        check = next(c for c in report.checks if c.name == "daemon-reachable")
        assert check.ok is True
        assert check.warn is True

    def test_daemon_reachable_ok_when_supervisor_running(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """roster with supervisorPid: 12345 → daemon-reachable is ok=True warn=False."""
        self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({"skipDangerousModePermissionPrompt": True}),
            roster_content=json.dumps({"supervisorPid": 12345, "workers": {}}),
        )
        report = run_doctor()
        check = next(c for c in report.checks if c.name == "daemon-reachable")
        assert check.ok is True
        assert check.warn is False

    def test_daemon_reachable_warns_on_missing_supervisor_pid(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """roster with workers but no supervisorPid → WARN, no KeyError."""
        self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({"skipDangerousModePermissionPrompt": True}),
            roster_content=json.dumps({"workers": {}}),
        )
        report = run_doctor()
        check = next(c for c in report.checks if c.name == "daemon-reachable")
        assert check.ok is True
        assert check.warn is True

    def test_claude_version_missing_binary_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """FileNotFoundError from claude binary → claude-version is ok=False."""

        def fake_run_not_found(*_a: object, **_kw: object) -> object:
            msg = "no claude"
            raise FileNotFoundError(msg)

        self._monkeypatch_paths(
            monkeypatch,
            tmp_config_dir,
            settings_content=json.dumps({"skipDangerousModePermissionPrompt": True}),
            roster_content=json.dumps({"supervisorPid": 12345}),
            fake_run=fake_run_not_found,
        )
        report = run_doctor()
        check = next(c for c in report.checks if c.name == "claude-version")
        assert check.ok is False


def test_report_ok_unaffected_by_warn_checks() -> None:
    """WARN checks have ok=True; DoctorReport.ok stays True; cw doctor exits 0."""
    # Construct a DoctorReport with only WARN checks (ok=True, warn=True)
    warn_check = CheckResult("bypass-disclaimer", ok=True, warn=True, detail="not set")
    report = DoctorReport(
        version="0.0.0",
        checks=[warn_check],
    )
    assert report.ok is True


# ---------------------------------------------------------------------------
# format_report footer tests
# ---------------------------------------------------------------------------


class TestFormatReportFooter:
    """format_report footer reflects ok/warn/fail state without contradicting."""

    def test_all_ok_no_warn_shows_healthy(self) -> None:
        """Only OK checks (no WARN, no FAIL) → 'status: healthy'."""
        report = DoctorReport(
            version="0.0.0",
            checks=[
                CheckResult("check-a", ok=True, warn=False, detail=""),
                CheckResult("check-b", ok=True, warn=False, detail=""),
            ],
        )
        rendered = format_report(report)
        assert rendered.endswith("status: healthy")

    def test_warn_checks_present_shows_advisory(self) -> None:
        """Any WARN check (ok=True, warn=True) → advisory footer, not plain healthy."""
        report = DoctorReport(
            version="0.0.0",
            checks=[
                CheckResult("bypass-disclaimer", ok=True, warn=True, detail="not set"),
                CheckResult("check-ok", ok=True, warn=False, detail=""),
            ],
        )
        rendered = format_report(report)
        # Must contain advisory wording — not plain 'healthy' by itself.
        assert "status: healthy — advisory warnings" in rendered
        # Exit-code contract: ok is still True, so this is NOT "problems detected".
        assert "problems detected" not in rendered

    def test_fail_check_shows_problems_detected(self) -> None:
        """Any FAIL check → 'status: problems detected'."""
        report = DoctorReport(
            version="0.0.0",
            checks=[
                CheckResult("check-fail", ok=False, warn=False, detail="broken"),
            ],
        )
        rendered = format_report(report)
        assert "status: problems detected" in rendered
        assert "healthy" not in rendered

    def test_clean_property_true_when_all_ok_no_warn(self) -> None:
        """DoctorReport.clean is True only when every check is ok and not warned."""
        report = DoctorReport(
            version="0.0.0",
            checks=[CheckResult("x", ok=True, warn=False, detail="")],
        )
        assert report.clean is True

    def test_clean_property_false_when_any_warn(self) -> None:
        """DoctorReport.clean is False when any check has warn=True."""
        report = DoctorReport(
            version="0.0.0",
            checks=[
                CheckResult("x", ok=True, warn=True, detail=""),
                CheckResult("y", ok=True, warn=False, detail=""),
            ],
        )
        assert report.clean is False

    def test_clean_property_false_when_any_fail(self) -> None:
        """DoctorReport.clean is False when any check has ok=False."""
        report = DoctorReport(
            version="0.0.0",
            checks=[CheckResult("x", ok=False, warn=False, detail="")],
        )
        assert report.clean is False


# ---------------------------------------------------------------------------
# _check_claude_version: version-floor and returncode tests
# ---------------------------------------------------------------------------


class TestCheckClaudeVersion:
    """Direct tests for _check_claude_version via monkeypatched subprocess.run."""

    def _mk_proc(
        self, stdout: str = "", returncode: int = 0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=""
        )

    def test_version_above_floor_ok_no_warn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Version >= 2.1.139 → ok=True, warn=False."""
        from cw.doctor import _check_claude_version

        monkeypatch.setattr(
            "cw.doctor.versions._sp.run",
            lambda *_a, **_kw: self._mk_proc("2.1.150 (Claude Code)\n"),
        )
        result = _check_claude_version()
        assert result.ok is True
        assert result.warn is False
        assert "2.1.150" in result.detail

    def test_version_equal_floor_ok_no_warn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Version == 2.1.139 → ok=True, warn=False (floor is inclusive)."""
        from cw.doctor import _check_claude_version

        monkeypatch.setattr(
            "cw.doctor.versions._sp.run",
            lambda *_a, **_kw: self._mk_proc("2.1.139 (Claude Code)\n"),
        )
        result = _check_claude_version()
        assert result.ok is True
        assert result.warn is False

    def test_version_below_floor_ok_and_warns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Version < 2.1.139 → ok=True, warn=True, detail contains upgrade hint."""
        from cw.doctor import _check_claude_version

        monkeypatch.setattr(
            "cw.doctor.versions._sp.run",
            lambda *_a, **_kw: self._mk_proc("2.0.0 (Claude Code)\n"),
        )
        result = _check_claude_version()
        assert result.ok is True
        assert result.warn is True
        assert "2.1.139" in result.detail

    def test_unparseable_version_ok_and_warns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-numeric version → ok=True, warn=True, detail mentions parse failure."""
        from cw.doctor import _check_claude_version

        monkeypatch.setattr(
            "cw.doctor.versions._sp.run",
            lambda *_a, **_kw: self._mk_proc("not-a-version\n"),
        )
        result = _check_claude_version()
        assert result.ok is True
        assert result.warn is True
        assert "could not parse" in result.detail

    def test_nonzero_returncode_ok_and_warns(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Binary exits non-zero → ok=True, warn=True, detail includes returncode."""
        from cw.doctor import _check_claude_version

        monkeypatch.setattr(
            "cw.doctor.versions._sp.run",
            lambda *_a, **_kw: self._mk_proc("some output\n", returncode=1),
        )
        result = _check_claude_version()
        assert result.ok is True
        assert result.warn is True
        assert "1" in result.detail  # returncode appears in detail


# ---------------------------------------------------------------------------
# _check_codex_capability: thin mapping over codex_capability_diagnosis (#1238)
# ---------------------------------------------------------------------------


class TestCheckCodexCapability:
    """_check_codex_capability maps the 3-state probe onto a CheckResult.

    Monkeypatches ``cw.doctor.versions.codex_capability_diagnosis`` directly — the
    subprocess/parse mechanics are covered in test_codex_executor.py.
    """

    def test_not_found_fails_with_install_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_codex_capability
        from cw.executor import CODEX_NOT_FOUND, CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.doctor.versions.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(CODEX_NOT_FOUND, "codex binary not found"),
        )
        result = _check_codex_capability()
        assert result.name == "codex-capability"
        assert result.ok is False
        assert "npm install -g @openai/codex" in result.detail

    def test_version_unknown_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from cw.doctor import _check_codex_capability
        from cw.executor import CODEX_VERSION_UNKNOWN, CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.doctor.versions.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(
                CODEX_VERSION_UNKNOWN, "could not parse version: garbage"
            ),
        )
        result = _check_codex_capability()
        assert result.ok is True
        assert result.warn is True
        assert "garbage" in result.detail

    def test_probe_timeout_warns_with_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_codex_capability
        from cw.executor import CODEX_VERSION_PROBE_TIMEOUT, CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.doctor.versions.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(
                CODEX_VERSION_PROBE_TIMEOUT, "codex --version timed out (10s)"
            ),
        )
        result = _check_codex_capability()
        assert result.ok is True
        assert result.warn is True
        assert "timed out (10s)" in result.detail
        assert "`cw dev-queue requeue`" in result.detail
        assert CODEX_VERSION_PROBE_TIMEOUT in result.detail

    def test_capable_ok_no_warn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from cw.doctor import _check_codex_capability
        from cw.executor import CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.doctor.versions.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(None, "0.144.5"),
        )
        result = _check_codex_capability()
        assert result.ok is True
        assert result.warn is False
        assert result.detail == "0.144.5"

    def test_run_doctor_includes_codex_capability_check(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from cw.executor import CodexCapabilityDiagnosis

        # Stub only claude-version so the REAL _check_codex_capability is wired
        # into run_doctor; drive its probe via codex_capability_diagnosis.
        monkeypatch.setattr(
            "cw.doctor.core._check_claude_version",
            lambda: CheckResult("claude-version", ok=True, detail="stubbed"),
        )
        monkeypatch.setattr(
            "cw.doctor.versions.codex_capability_diagnosis",
            lambda: CodexCapabilityDiagnosis(None, "0.144.5"),
        )
        report = run_doctor()
        codex_checks = [c for c in report.checks if c.name == "codex-capability"]
        assert len(codex_checks) == 1
        assert codex_checks[0].ok is True
        assert codex_checks[0].detail == "0.144.5"


# ---------------------------------------------------------------------------
# _check_ssh_key_loaded: diagnostic surfacing of #927's SSH-key preflight
# gate (#1400)
# ---------------------------------------------------------------------------


class TestCheckSshKeyLoaded:
    """_check_ssh_key_loaded reports ssh-agent key state, never fails (#1400).

    Monkeypatches ``cw.doctor.versions.check_ssh_key_available`` directly —
    the ssh-add/IdentityAgent subprocess mechanics are covered in
    test_ssh.py.
    """

    def test_key_loaded_ok_no_warn(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from cw.doctor.versions import _check_ssh_key_loaded

        monkeypatch.setattr("cw.doctor.versions.check_ssh_key_available", lambda: True)
        result = _check_ssh_key_loaded()
        assert result.name == "ssh-key-loaded"
        assert result.ok is True
        assert result.warn is False

    def test_key_not_loaded_ok_and_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from cw.doctor.versions import _check_ssh_key_loaded

        monkeypatch.setattr("cw.doctor.versions.check_ssh_key_available", lambda: False)
        result = _check_ssh_key_loaded()
        assert result.ok is True
        assert result.warn is True
        assert "ssh-add" in result.detail


# ---------------------------------------------------------------------------
# Direct tests for loader failure paths covered by narrowed BLE excepts
# (src/cw/doctor.py:124 _check_config_file, :163 _check_dev_queue)
# ---------------------------------------------------------------------------


class TestCheckConfigFileLoaderFailure:
    """_check_config_file returns ok=False when load_clients raises a narrowed type."""

    def test_yaml_error_from_load_clients_is_reported_as_fail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """yaml.YAMLError from load_clients → ok=False, parse-failure detail."""
        import yaml

        from cw.config import clients_file
        from cw.doctor import _check_config_file

        # File must exist so the try/except path runs (existence-true branch
        # short-circuits to ok=True before reaching the loader).
        clients_file().write_text("not: valid: yaml: here")

        yaml_msg = "malformed clients.yaml"

        def fake_load_clients() -> object:
            raise yaml.YAMLError(yaml_msg)

        monkeypatch.setattr("cw.doctor._deps.load_clients", fake_load_clients)
        result = _check_config_file()
        assert result.ok is False
        assert "parse failed" in result.detail
        assert yaml_msg in result.detail


class TestCheckConfigFileRemovedLocalBackend:
    """#3995: ``backend: local`` in clients.yaml is a doctor FAIL naming the removal."""

    def test_removed_backend_is_reported_as_parse_failure(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.config import clients_file
        from cw.doctor import _check_config_file

        ws_dir = tmp_path / "ws"
        ws_dir.mkdir()
        clients_file().write_text(
            "clients:\n"
            "  acme:\n"
            f"    workspace_path: {ws_dir}\n"
            "    pipeline:\n"
            "      executors:\n"
            "        impl:\n"
            "          backend: local\n"
        )
        result = _check_config_file()
        assert result.ok is False
        assert "parse failed" in result.detail
        assert "removed (#3995" in result.detail


class TestCheckConfigFileRemovedSandboxKey:
    """#4253: a removed sandbox key in clients.yaml is a doctor FAIL naming it."""

    def test_removed_sandbox_key_is_reported_as_parse_failure(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.config import clients_file
        from cw.doctor import _check_config_file

        ws_dir = tmp_path / "ws"
        ws_dir.mkdir()
        clients_file().write_text(
            "clients:\n"
            "  acme:\n"
            f"    workspace_path: {ws_dir}\n"
            "    pipeline:\n"
            "      executors:\n"
            "        review:\n"
            "          backend: codex\n"
            "          fix_sandbox_mode: workspace-write\n"
        )
        result = _check_config_file()
        assert result.ok is False
        assert "parse failed" in result.detail
        assert "fix_sandbox_mode" in result.detail
        assert "removed (#4253" in result.detail


class TestCheckOrchestratorConfigLoaderFailure:
    """_check_orchestrator_config mirrors _check_config_file's loader-failure
    reporting (#1200) — the pre-#1200 body never actually called
    load_orchestrator_config(), so a typo'd orchestrator.yaml key crashed
    `cw doctor` via an unguarded traceback rather than reporting ok=False
    here."""

    def test_config_validation_error_from_loader_is_reported_as_fail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """ConfigValidationError from load_orchestrator_config → ok=False,
        parse-failure detail."""
        from cw.config import orchestrator_config_file
        from cw.doctor import _check_orchestrator_config
        from cw.exceptions import ConfigValidationError

        # File must exist so the try/except path runs (existence-true branch
        # short-circuits to ok=True before reaching the loader).
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_text("bogus_field: 1\n")

        error_msg = "malformed orchestrator.yaml"

        def fake_load_orchestrator_config() -> object:
            raise ConfigValidationError(error_msg)

        monkeypatch.setattr(
            "cw.doctor.config_checks.load_orchestrator_config",
            fake_load_orchestrator_config,
        )
        result = _check_orchestrator_config()
        assert result.ok is False
        assert "parse failed" in result.detail
        assert error_msg in result.detail


class TestRunDoctorInvalidUtf8Config:
    """An invalid-UTF-8 config file is reported, not a traceback (#2554)."""

    @pytest.mark.parametrize("check_name", ["orchestrator.yaml", "clients.yaml"])
    def test_run_doctor_reports_failed_check_and_completes(
        self,
        check_name: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        from cw.config import clients_file, orchestrator_config_file

        _stub_claude_version_ok(monkeypatch)
        target = (
            orchestrator_config_file()
            if check_name == "orchestrator.yaml"
            else clients_file()
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(INVALID_UTF8)

        report = run_doctor()

        check = next(c for c in report.checks if c.name == check_name)
        assert check.ok is False
        assert "parse failed" in check.detail
        assert "not valid UTF-8" in check.detail
        assert "s3cr3t-marker" not in check.detail
        assert "0xff" not in check.detail
        assert report.ok is False
        names = {c.name for c in report.checks}
        assert {
            "sessions.json",
            "dev_queue.json",
            "inbox-size",
            "sessions-size",
            "claude-version",
            "codex-capability",
        } <= names
        assert report.wedge_findings == []

    def test_cli_doctor_invalid_utf8_orchestrator_fails_without_traceback(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from cw.config import orchestrator_config_file

        _stub_claude_version_ok(monkeypatch)
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_bytes(INVALID_UTF8)

        result = CliRunner().invoke(main, ["doctor"])

        assert result.exit_code == 1
        assert "orchestrator.yaml" in result.output
        assert "FAIL" in result.output
        assert "not valid UTF-8" in result.output
        assert "Traceback" not in result.output
        assert not isinstance(result.exception, UnicodeDecodeError)


class TestCheckDevQueueLoaderFailure:
    """_check_dev_queue returns ok=False when load_dev_queue raises a narrowed type."""

    def test_json_decode_error_from_load_dev_queue_is_reported_as_fail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """JSONDecodeError from load_dev_queue → ok=False, load-failure detail."""
        from cw.doctor import _check_dev_queue

        json_msg = "corrupt dev_queue.json"

        def fake_load_dev_queue() -> object:
            raise json.JSONDecodeError(json_msg, "", 0)

        monkeypatch.setattr("cw.doctor._deps.load_dev_queue", fake_load_dev_queue)
        result = _check_dev_queue()
        assert result.ok is False
        assert "load failed" in result.detail


class TestCheckWorkspacePaths:
    """Tests for _check_workspace_paths doctor check."""

    def test_missing_workspace_returns_fail_result(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Client with non-existent workspace_path returns ok=False."""
        from cw.doctor import _check_workspace_paths

        missing_dir = tmp_path / "nonexistent"
        # Write clients.yaml with missing path
        write_clients_yaml(ClientSpec("bad-client", missing_dir, default_branch="main"))

        results = _check_workspace_paths()

        assert len(results) == 1
        assert results[0].ok is False
        assert "bad-client" in results[0].name
        assert "does not exist" in results[0].detail

    def test_existing_workspace_returns_no_results(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Client with existing workspace_path returns no results (all ok)."""
        from cw.doctor import _check_workspace_paths

        existing_dir = tmp_path / "real-ws"
        existing_dir.mkdir()
        write_clients_yaml(ClientSpec("ok-client", existing_dir, default_branch="main"))

        results = _check_workspace_paths()

        assert results == []

    def test_missing_clients_yaml_returns_empty(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """No clients.yaml → _check_workspace_paths returns [] (no crash)."""
        from cw.doctor import _check_workspace_paths

        results = _check_workspace_paths()
        assert results == []

    def test_load_clients_exception_returns_empty(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """load_clients() raising any exception returns [] (no crash)."""
        from cw.doctor import _check_workspace_paths

        def boom() -> object:
            msg = "unexpected parse error"
            raise RuntimeError(msg)

        monkeypatch.setattr("cw.doctor._deps.load_clients", boom)
        results = _check_workspace_paths()
        assert results == []

    def test_run_doctor_includes_workspace_check(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_doctor surfaces workspace path failures in the report."""
        _stub_claude_version_ok(monkeypatch)
        missing_dir = tmp_path / "nonexistent"
        write_clients_yaml(ClientSpec("bad-client", missing_dir, default_branch="main"))

        report = run_doctor()

        workspace_checks = [c for c in report.checks if c.name.startswith("workspace/")]
        assert len(workspace_checks) == 1
        assert workspace_checks[0].ok is False


# ---------------------------------------------------------------------------
# Wedge detection tests
# ---------------------------------------------------------------------------


class TestWedgeFindingDataclass:
    """WedgeFinding dataclass structure and DoctorReport integration."""

    def test_fields_exist(self) -> None:
        from cw.doctor import WedgeFinding

        wf = WedgeFinding(
            wedge_class="wedge/task-running-no-session",
            session_id="abc",
            ticket_id="123",
            recipe="run cw doctor --reap",
            state_file="/tmp/x.json",
        )
        assert wf.wedge_class == "wedge/task-running-no-session"
        assert wf.session_id == "abc"
        assert wf.ticket_id == "123"
        assert wf.recipe == "run cw doctor --reap"
        assert wf.state_file == "/tmp/x.json"

    def test_doctor_report_has_wedge_findings(self) -> None:
        from cw.doctor import DoctorReport

        report = DoctorReport(version="0.0.0", checks=[])
        assert report.wedge_findings == []

    def test_wedge_findings_do_not_affect_ok(self) -> None:
        from cw.doctor import DoctorReport, WedgeFinding

        wf = WedgeFinding(
            wedge_class="wedge/task-running-no-session",
            session_id="abc",
            ticket_id="123",
            recipe="fix it",
            state_file="/tmp/x.json",
        )
        report = DoctorReport(
            version="0.0.0",
            checks=[CheckResult("check-a", ok=True, detail="")],
            wedge_findings=[wf],
        )
        assert report.ok is True


class TestWedgeTaskRunningNoSession:
    """wedge/task-running-no-session detection logic."""

    def test_orphan_detected_null_session_id(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from cw.config import save_state
        from cw.doctor import _check_wedge_task_running_no_session
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        # Task created long ago with session_id=None
        old_time = datetime.now(UTC) - timedelta(seconds=120)
        task = TicketTask(
            ticket_id="TST-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=None,
            created_at=old_time,
        )
        state = CwState(sessions=[])
        save_state(state)
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_no_session(state, queue)
        assert len(findings) == 1
        assert findings[0].wedge_class == "wedge/task-running-no-session"

    def test_grace_window_skips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from cw.doctor import _check_wedge_task_running_no_session
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        # Task created 5 seconds ago
        recent_time = datetime.now(UTC) - timedelta(seconds=5)
        task = TicketTask(
            ticket_id="TST-2",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=None,
            created_at=recent_time,
        )
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_no_session(state, queue)
        assert findings == []

    def test_active_session_skips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from cw.doctor import _check_wedge_task_running_no_session
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )

        session = Session(
            id="live-sess",
            name="client-a/auto-dev/TST-3",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp"),
        )
        old_time = datetime.now(UTC) - timedelta(seconds=120)
        task = TicketTask(
            ticket_id="TST-3",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="live-sess",
            created_at=old_time,
        )
        state = CwState(sessions=[session])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_no_session(state, queue)
        assert findings == []

    def test_correct_fields(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from cw.doctor import _check_wedge_task_running_no_session
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        old_time = datetime.now(UTC) - timedelta(seconds=120)
        task = TicketTask(
            ticket_id="TST-99",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=None,
            created_at=old_time,
        )
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_no_session(state, queue)
        assert len(findings) == 1
        f = findings[0]
        assert f.ticket_id == "TST-99"
        assert "PENDING" in f.recipe or "revert" in f.recipe.lower()

    def test_backgrounded_session_skips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime, timedelta

        from cw.doctor import _check_wedge_task_running_no_session
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )

        session = Session(
            id="bg-sess",
            name="client-a/auto-dev/TST-BG",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.BACKGROUNDED,
            workspace_path=Path("/tmp"),
        )
        old_time = datetime.now(UTC) - timedelta(seconds=120)
        task = TicketTask(
            ticket_id="TST-BG",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="bg-sess",
            created_at=old_time,
        )
        state = CwState(sessions=[session])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_no_session(state, queue)
        assert findings == []


class TestWedgeTaskRunningCompletedSession:
    """wedge/task-running-completed-session detection logic."""

    def _make_completed_session(
        self, tmp_path: Path, sid: str = "comp-sess"
    ) -> Session:
        from datetime import UTC, datetime

        from cw.models import CompletionReason, SessionOrigin, SessionStatus

        return _make_daemon_session(
            id=sid,
            name="client-a/auto-dev/TST-C1",
            client="client-a",
            origin=SessionOrigin.USER,
            status=SessionStatus.COMPLETED,
            workspace_path=tmp_path,
            surface_ref=None,
            worktree_path=None,
            completed_reason=CompletionReason.NORMAL,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def test_detected_completed_session(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_task_running_completed_session
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        session = self._make_completed_session(tmp_path)
        task = TicketTask(
            ticket_id="TST-C1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="comp-sess",
        )
        state = CwState(sessions=[session])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_completed_session(state, queue)
        assert len(findings) == 1
        assert findings[0].wedge_class == "wedge/task-running-completed-session"

    def test_not_detected_active_session(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime

        from cw.doctor import _check_wedge_task_running_completed_session
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )

        session = Session(
            id="active-sess",
            name="client-a/auto-dev/TST-C2",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        task = TicketTask(
            ticket_id="TST-C2",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="active-sess",
        )
        state = CwState(sessions=[session])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_completed_session(state, queue)
        assert findings == []

    def test_not_detected_null_session_id(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_task_running_completed_session
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="TST-C3",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=None,
        )
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_completed_session(state, queue)
        assert findings == []

    def test_correct_fields(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_task_running_completed_session
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        session = self._make_completed_session(tmp_path, sid="comp-sess-field")
        task = TicketTask(
            ticket_id="TST-CF",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="comp-sess-field",
        )
        state = CwState(sessions=[session])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_task_running_completed_session(state, queue)
        assert len(findings) == 1
        f = findings[0]
        assert "PENDING" in f.recipe


def _gh_cwd_recorder() -> tuple[Callable[..., object], list[tuple[str, Path | None]]]:
    """Build a ``fake_run`` for the repo-ahead check plus a ``pr list`` cwd log.

    Every ``pr list`` call records ``(--head value, cwd kwarg)`` and returns an
    empty PR list (no open PR); ``remote get-url`` and ``ls-remote`` succeed so
    the check reaches the gh lookup (#2798).
    """
    calls: list[tuple[str, Path | None]] = []

    class _Proc:
        def __init__(self, rc: int, out: str) -> None:
            self.returncode = rc
            self.stdout = out

    def fake_run(args: list[str], **_kw: object) -> _Proc:
        if "remote" in args and "get-url" in args:
            return _Proc(0, "https://github.com/org/repo.git\n")
        if "ls-remote" in args:
            return _Proc(0, "abc123\trefs/heads/x\n")
        if "pr" in args and "list" in args:
            cwd = _kw.get("cwd")
            assert cwd is None or isinstance(cwd, Path)
            calls.append((args[args.index("--head") + 1], cwd))
            return _Proc(0, "[]\n")
        return _Proc(0, "")

    return fake_run, calls


class TestWedgeRepoAheadOfQueue:
    """wedge/repo-ahead-of-queue detection logic."""

    def _make_running_task(
        self,
        tmp_path: Path,
        ticket_id: str = "TST-R1",
        session_id: str | None = None,
    ) -> TicketTask:
        from cw.models import QueueItemStatus

        return _make_ticket_task(
            ticket_id=ticket_id,
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            worktree_path=tmp_path,
        )

    def test_ahead_no_pr_emits_warn_recipe(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:

        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(
            tmp_path, ticket_id="TST-R1", session_id="sess-r1"
        )
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        call_count = [0]

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            call_count[0] += 1
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                return _Proc(0, "abc123\trefs/heads/auto-dev/TST-R1\n")
            if "pr" in args and "list" in args:
                return _Proc(0, "[]\n")
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        findings = _check_wedge_repo_ahead(state, queue)
        assert len(findings) == 1
        f = findings[0]
        assert f.wedge_class == "wedge/repo-ahead-of-queue"
        assert "no open PR" in f.recipe
        assert "cw spawn complete sess-r1 --status shipped" in f.recipe
        assert "cw spawn-complete" not in f.recipe

    def test_ahead_open_pr_emits_shipped_recipe(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        import json

        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(
            tmp_path, ticket_id="TST-R2", session_id="sess-r2"
        )
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                return _Proc(0, "abc123\trefs/heads/auto-dev/TST-R2\n")
            if "pr" in args and "list" in args:
                return _Proc(0, json.dumps([{"number": 1666}]))
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        findings = _check_wedge_repo_ahead(state, queue)
        assert len(findings) == 1
        assert "has OPEN PR" in findings[0].recipe
        assert "cw spawn complete sess-r2 --status shipped" in findings[0].recipe
        assert "cw spawn-complete" not in findings[0].recipe

    def test_not_ahead_no_finding(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-R3")
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                return _Proc(0, "")  # empty — not ahead
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        findings = _check_wedge_repo_ahead(state, queue)
        assert findings == []

    def test_ls_remote_fail_no_finding(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-R4")
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                return _Proc(1, "")  # failure
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        findings = _check_wedge_repo_ahead(state, queue)
        assert findings == []

    def test_worktree_path_none_skips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="TST-R5",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            worktree_path=None,
        )
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])
        findings = _check_wedge_repo_ahead(state, queue)
        assert findings == []

    def test_branch_resolution_uses_session_branch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from datetime import UTC, datetime

        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )

        session = Session(
            id="sess-branch",
            name="client-a/auto-dev/TST-R6",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            branch="my-branch",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        task = TicketTask(
            ticket_id="TST-R6",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="sess-branch",
            worktree_path=tmp_path,
        )
        state = CwState(sessions=[session])
        queue = DevQueueStore(tasks=[task])

        ls_remote_args_seen: list[list[str]] = []

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                ls_remote_args_seen.append(list(args))
                return _Proc(0, "abc123\trefs/heads/my-branch\n")
            if "pr" in args and "list" in args:
                return _Proc(0, "[]\n")
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        _check_wedge_repo_ahead(state, queue)
        # The ls-remote call must reference my-branch, not auto-dev/TST-R6
        assert any("my-branch" in str(a) for a in ls_remote_args_seen)

    def test_ls_remote_timeout_no_finding(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        import subprocess

        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-RT1")
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                raise subprocess.TimeoutExpired(cmd=args, timeout=10)
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        findings = _check_wedge_repo_ahead(state, queue)
        assert findings == []

    def test_gh_pr_timeout_emits_finding_with_empty_prs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        import subprocess

        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-RT2")
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                return _Proc(0, "abc123\trefs/heads/auto-dev/TST-RT2\n")
            if "pr" in args and "list" in args:
                raise subprocess.TimeoutExpired(cmd=args, timeout=10)
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        # TimeoutExpired on gh pr list → treated as no PRs → recipe mentions no open PR
        findings = _check_wedge_repo_ahead(state, queue)
        assert len(findings) == 1
        assert "no open PR" in findings[0].recipe
        # No session_id on the task -> the recipe keeps a fillable placeholder.
        assert "cw spawn complete <session_id> --status shipped" in findings[0].recipe

    def test_gh_missing_emits_finding_as_no_open_pr(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-RT3")
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(args: list[str], **_kw: object) -> _Proc:
            if "remote" in args and "get-url" in args:
                return _Proc(0, "https://github.com/org/repo.git\n")
            if "ls-remote" in args:
                return _Proc(0, "abc123\trefs/heads/auto-dev/TST-RT3\n")
            if "pr" in args and "list" in args:
                raise FileNotFoundError(args[0])
            return _Proc(0, "")

        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        # gh missing folds into the no-open-PR branch, as the old helper did.
        findings = _check_wedge_repo_ahead(state, queue)
        assert len(findings) == 1
        assert "no open PR" in findings[0].recipe

    def test_load_clients_raising_degrades_to_no_findings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        """A broken clients.yaml must not crash the wedge check (run_doctor)."""
        from cw.doctor import _check_wedge_repo_ahead
        from cw.exceptions import CwError
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-RC1")
        state = CwState(sessions=[])
        queue = DevQueueStore(tasks=[task])

        def _raise() -> dict[str, object]:
            msg = "clients.yaml unreadable"
            raise CwError(msg)

        class _Proc:
            def __init__(self, rc: int, out: str) -> None:
                self.returncode = rc
                self.stdout = out

        def fake_run(_args: list[str], **_kw: object) -> _Proc:
            # No remote configured → wedge check skips the task.
            return _Proc(1, "")

        monkeypatch.setattr("cw.doctor._deps.load_clients", _raise)
        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)
        # The CwError from load_clients must be swallowed (degrade to no
        # clients), not propagate out of the wedge check.
        assert _check_wedge_repo_ahead(state, queue) == []

    def test_pr_lookup_scoped_to_each_tasks_worktree_with_two_clients(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        """Each task's gh PR lookup runs in its own worktree (#2798)."""
        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from tests._clients_yaml import ClientSpec

        wt_a = tmp_path / "wt-a"
        wt_b = tmp_path / "wt-b"
        wt_a.mkdir()
        wt_b.mkdir()
        write_clients_yaml(
            ClientSpec("client-a", workspace_path=tmp_path / "repo-a"),
            ClientSpec("client-b", workspace_path=tmp_path / "repo-b"),
        )
        task_a = _make_ticket_task(
            ticket_id="TST-A1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            worktree_path=wt_a,
        )
        task_b = _make_ticket_task(
            ticket_id="TST-B1",
            client="client-b",
            status=QueueItemStatus.RUNNING,
            worktree_path=wt_b,
        )
        fake_run, calls = _gh_cwd_recorder()
        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)

        findings = _check_wedge_repo_ahead(
            CwState(sessions=[]), DevQueueStore(tasks=[task_a, task_b])
        )

        assert len(findings) == 2
        assert [cwd for _branch, cwd in calls] == [wt_a, wt_b]

    def test_single_client_findings_unchanged_and_scoped_to_worktree(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_wedge_repo_ahead
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(
            tmp_path, ticket_id="TST-R1", session_id="sess-r1"
        )
        fake_run, calls = _gh_cwd_recorder()
        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)

        findings = _check_wedge_repo_ahead(
            CwState(sessions=[]), DevQueueStore(tasks=[task])
        )

        assert len(findings) == 1
        assert findings[0].recipe == (
            "Branch dev/TST-R1 is ahead of main with no open PR. "
            "Suggested: open the PR, then cw spawn complete sess-r1 "
            "--status shipped."
        )
        assert calls == [("dev/TST-R1", tmp_path)]

    def test_pr_lookup_cwd_is_worktree_even_when_clients_yaml_broken(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tmp_config_dir: Path
    ) -> None:
        """The cwd comes from the task, so a broken clients.yaml cannot unscope it."""
        from cw.doctor import _check_wedge_repo_ahead
        from cw.exceptions import CwError
        from cw.models import CwState, DevQueueStore

        task = self._make_running_task(tmp_path, ticket_id="TST-RC2")

        def _raise() -> dict[str, object]:
            msg = "clients.yaml unreadable"
            raise CwError(msg)

        fake_run, calls = _gh_cwd_recorder()
        monkeypatch.setattr("cw.doctor._deps.load_clients", _raise)
        monkeypatch.setattr("cw.doctor.wedge.task_running.run_git", fake_run)
        monkeypatch.setattr("cw.gh._sp.run", fake_run)

        findings = _check_wedge_repo_ahead(
            CwState(sessions=[]), DevQueueStore(tasks=[task])
        )

        assert len(findings) == 1
        assert [cwd for _branch, cwd in calls] == [tmp_path]


class TestWedgeReapRecipes:
    """_reap_wedge_findings applies correct mutations per wedge class."""

    def _make_session(self, tmp_path: Path, sid: str = "reap-sess") -> Session:
        from datetime import UTC, datetime

        from cw.models import SessionOrigin

        return _make_daemon_session(
            id=sid,
            name="client-a/auto-dev/TST-REAP",
            client="client-a",
            origin=SessionOrigin.USER,
            workspace_path=tmp_path,
            surface_ref="s:0.1",
            worktree_path=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def test_class2_reap_reverts_queue_only(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import WedgeFinding, _reap_wedge_findings
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="TST-C2",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=None,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        from cw.config import state_file as _sf

        finding = WedgeFinding(
            wedge_class="wedge/task-running-no-session",
            session_id=None,
            ticket_id="TST-C2",
            recipe="fix",
            state_file=str(_sf()),
            client="client-a",
        )

        assert _reap_wedge_findings([finding]) is None

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-C2")
        assert t.status == QueueItemStatus.PENDING

    @staticmethod
    def _timeout_findings(*, with_routed: bool = False) -> list[WedgeFinding]:
        """Class-2 + two class-6 phantoms + class-10 (+ class-11) findings (#2504)."""
        from cw.doctor.routed_result_wedge import WEDGE_ROUTED_RESULT_STRANDED
        from cw.doctor.wedge import (
            _WEDGE_ACTIVE_NO_DAEMON_ENTRY,
            _WEDGE_LEAKED_DAEMON_WORKER,
        )

        findings = [
            WedgeFinding(
                wedge_class="wedge/task-running-no-session",
                session_id=None,
                ticket_id="TST-C2",
                recipe="fix",
                state_file="",
                client="client-a",
            ),
            *(
                WedgeFinding(
                    wedge_class=_WEDGE_ACTIVE_NO_DAEMON_ENTRY,
                    session_id=sid,
                    ticket_id=None,
                    recipe="fix",
                    state_file="",
                )
                for sid in ("phantom-1", "phantom-2")
            ),
            WedgeFinding(
                wedge_class=_WEDGE_LEAKED_DAEMON_WORKER,
                session_id=None,
                ticket_id=None,
                recipe="fix",
                state_file="",
            ),
        ]
        if with_routed:
            findings.append(
                WedgeFinding(
                    wedge_class=WEDGE_ROUTED_RESULT_STRANDED,
                    session_id="routed-1",
                    ticket_id=None,
                    recipe="fix",
                    state_file="",
                )
            )
        return findings

    @staticmethod
    def _lock_timeout(tmp_config_dir: Path) -> Exception:
        from cw.exceptions import SessionsLockTimeoutError

        msg = "sessions lock held"
        return SessionsLockTimeoutError(
            msg, lock_path=tmp_config_dir / ".sessions.lock", waited_s=60.0
        )

    def _patch_reaps(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        *,
        timeout_on: set[str],
        found: bool = True,
    ) -> tuple[list[tuple[str, dict[str, object]]], list[int]]:
        """Patch the per-session reap and the leaked-worker sweep; return spies."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="TST-C2",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id=None,
                    )
                ]
            )
        )
        reap_calls: list[tuple[str, dict[str, object]]] = []
        sweeps: list[int] = []

        def _reap(selector: str, **kwargs: object) -> bool:
            reap_calls.append((selector, kwargs))
            if selector in timeout_on:
                raise self._lock_timeout(tmp_config_dir)
            return found

        monkeypatch.setattr("cw.doctor.wedge.reap._reap_session_by_selector", _reap)
        monkeypatch.setattr(
            "cw.doctor.wedge.reap.sweep_leaked_daemon_workers",
            lambda *_a, **_k: sweeps.append(1),
        )
        return reap_calls, sweeps

    def test_daemon_reap_timeout_is_reported_and_leaked_sweep_still_runs(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """A bounded reap timeout is reported, not raised; the sweep still runs (#2504).

        The queue revert is saved BEFORE the per-session reaps and stays; the
        first timeout stops the remaining reaps (listed as NOT reaped), the
        lock-free class-10 sweep still runs, and the failure comes back as a
        failing ``wedge-reap`` check instead of a bare exception.
        """
        from cw.dev_queue import load_dev_queue
        from cw.doctor import _reap_wedge_findings
        from cw.doctor.wedge import _WEDGE_ACTIVE_NO_DAEMON_ENTRY
        from cw.models import QueueItemStatus

        reap_calls, sweeps = self._patch_reaps(
            monkeypatch, tmp_config_dir, timeout_on={"phantom-1", "phantom-2"}
        )

        result = _reap_wedge_findings(self._timeout_findings())

        assert result is not None
        assert result.name == "wedge-reap"
        assert result.ok is False
        assert reap_calls == [
            (
                "phantom-1",
                {"proposed_action": _WEDGE_ACTIVE_NO_DAEMON_ENTRY, "bounded": True},
            )
        ]
        assert sweeps == [1]
        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "TST-C2")
        assert task.status == QueueItemStatus.PENDING
        segments = result.detail.split("; ")
        assert "NOT reaped: phantom-1, phantom-2" in segments
        assert "queue revert saved" in segments
        assert "leaked-worker sweep: ran" in segments
        assert "sessions lock held" in segments
        assert "reaped:" not in result.detail.replace("NOT reaped:", "")
        assert "cw doctor --reap" in result.detail

    def test_later_reap_timeout_lists_reaped_and_not_reaped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """First reap lands, second times out: both outcomes are named (#2504)."""
        from cw.doctor import _reap_wedge_findings

        reap_calls, sweeps = self._patch_reaps(
            monkeypatch, tmp_config_dir, timeout_on={"phantom-2"}
        )

        result = _reap_wedge_findings(self._timeout_findings())

        assert result is not None
        assert result.ok is False
        assert [sid for sid, _ in reap_calls] == ["phantom-1", "phantom-2"]
        assert sweeps == [1]
        segments = result.detail.split("; ")
        assert "reaped: phantom-1" in segments
        assert "NOT reaped: phantom-2" in segments
        assert not any(seg.startswith("not found:") for seg in segments)

    def test_reap_that_matches_no_session_is_listed_as_not_found(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """A False return (no matching session) counts as reaped and as not found."""
        from cw.doctor import _reap_wedge_findings

        self._patch_reaps(
            monkeypatch, tmp_config_dir, timeout_on={"phantom-2"}, found=False
        )

        result = _reap_wedge_findings(self._timeout_findings())

        assert result is not None
        segments = result.detail.split("; ")
        assert "reaped: phantom-1" in segments
        assert "not found: phantom-1" in segments
        assert "NOT reaped: phantom-2" in segments

    def test_routed_result_close_is_skipped_after_a_reap_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """The class-11 close shares the bounded lock, so it is skipped (#2504)."""
        from cw.doctor import _reap_wedge_findings

        _reap_calls, sweeps = self._patch_reaps(
            monkeypatch, tmp_config_dir, timeout_on={"phantom-1"}
        )
        routed_calls: list[object] = []
        monkeypatch.setattr(
            "cw.doctor.wedge.reap.reap_routed_result_findings",
            lambda findings: routed_calls.append(findings) or [],
        )

        result = _reap_wedge_findings(self._timeout_findings(with_routed=True))

        assert result is not None
        assert routed_calls == []
        assert sweeps == [1]
        assert "routed-result close: not attempted" in result.detail.split("; ")

    def test_routed_result_close_timeout_is_reported(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """A class-11 lock timeout (class-6 fine) is caught and reported (#2504)."""
        from cw.doctor import _reap_wedge_findings

        _reap_calls, sweeps = self._patch_reaps(
            monkeypatch, tmp_config_dir, timeout_on=set()
        )

        def _routed_timeout(_findings: object) -> list[str]:
            raise self._lock_timeout(tmp_config_dir)

        monkeypatch.setattr(
            "cw.doctor.wedge.reap.reap_routed_result_findings", _routed_timeout
        )

        result = _reap_wedge_findings(self._timeout_findings(with_routed=True))

        assert result is not None
        assert result.name == "wedge-reap"
        assert result.ok is False
        assert sweeps == [1]
        segments = result.detail.split("; ")
        assert "reaped: phantom-1, phantom-2" in segments
        assert "routed-result close: timed out" in segments
        assert not any(seg.startswith("NOT reaped:") for seg in segments)

    def test_no_timeout_returns_none_and_runs_everything(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """The success path is silent: ``None`` is returned (#2504)."""
        from cw.doctor import _reap_wedge_findings

        reap_calls, sweeps = self._patch_reaps(
            monkeypatch, tmp_config_dir, timeout_on=set()
        )
        routed_calls: list[object] = []
        monkeypatch.setattr(
            "cw.doctor.wedge.reap.reap_routed_result_findings",
            lambda findings: routed_calls.append(findings) or [],
        )

        result = _reap_wedge_findings(self._timeout_findings(with_routed=True))

        assert result is None
        assert [sid for sid, _ in reap_calls] == ["phantom-1", "phantom-2"]
        assert len(routed_calls) == 1
        assert sweeps == [1]

    def test_real_held_lock_yields_failing_check_and_session_stays_active(
        self,
        held_sessions_lock: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """A really held sessions lock times out before any mutation (#2504)."""
        from cw._flock import SESSIONS_LOCK_TIMEOUT_ENV
        from cw.config import load_state
        from cw.doctor import _reap_wedge_findings
        from cw.doctor.wedge import _WEDGE_ACTIVE_NO_DAEMON_ENTRY
        from cw.models import SessionStatus

        monkeypatch.setenv(SESSIONS_LOCK_TIMEOUT_ENV, "0.05")
        _seed_sessions(self._make_session(tmp_path, "phantom-real"))
        finding = WedgeFinding(
            wedge_class=_WEDGE_ACTIVE_NO_DAEMON_ENTRY,
            session_id="phantom-real",
            ticket_id=None,
            recipe="fix",
            state_file="",
        )

        result = _reap_wedge_findings([finding])

        assert result is not None
        assert result.name == "wedge-reap"
        assert result.ok is False
        assert str(held_sessions_lock) in result.detail
        assert "NOT reaped: phantom-real" in result.detail.split("; ")
        session = load_state().find_by_name_or_id("phantom-real")
        assert session is not None
        assert session.status == SessionStatus.ACTIVE

    def test_class3_reap_reverts_queue_only(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import WedgeFinding, _reap_wedge_findings
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="TST-C3",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="some-completed-sess",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        from cw.config import state_file as _sf

        finding = WedgeFinding(
            wedge_class="wedge/task-running-completed-session",
            session_id="some-completed-sess",
            ticket_id="TST-C3",
            recipe="fix",
            state_file=str(_sf()),
            client="client-a",
        )

        _reap_wedge_findings([finding])

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-C3")
        assert t.status == QueueItemStatus.PENDING

    def test_class4_no_reap_action(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import WedgeFinding, _reap_wedge_findings
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="TST-C4",
            client="client-a",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        from cw.config import state_file as _sf

        finding = WedgeFinding(
            wedge_class="wedge/repo-ahead-of-queue",
            session_id=None,
            ticket_id="TST-C4",
            recipe="advisory",
            state_file=str(_sf()),
        )

        _reap_wedge_findings([finding])

        # advisory only — queue should remain RUNNING
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-C4")
        assert t.status == QueueItemStatus.RUNNING

    def test_reap_false_no_mutations(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """run_doctor(reap=False) must not trigger _reap_wedge_findings."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask

        session = self._make_session(tmp_path, sid="no-reap-sess")
        state = CwState(sessions=[session])
        save_state(state)

        task = TicketTask(
            ticket_id="TST-NOREAP",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="no-reap-sess",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        # Monkeypatch to prevent wedge check from modifying the report
        monkeypatch.setattr(
            "cw.doctor.core._check_wedge_task_running_no_session",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "cw.doctor.core._check_wedge_task_running_completed_session",
            lambda *_a, **_kw: [],
        )
        monkeypatch.setattr(
            "cw.doctor.core._check_wedge_repo_ahead",
            lambda *_a, **_kw: [],
        )

        # run_doctor without --reap, queue should remain RUNNING
        from cw.doctor import run_doctor

        _stub_claude_version_ok(monkeypatch)
        run_doctor(reap=False)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-NOREAP")
        assert t.status == QueueItemStatus.RUNNING


class TestDoctorJsonMode:
    """cw doctor --json produces parseable JSON with required structure."""

    def test_output_is_valid_json(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        import json

        from click.testing import CliRunner

        from cw.cli import main

        _stub_claude_version_ok(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--json"])
        assert result.exit_code == 0, result.output
        json.loads(result.output)  # must not raise

    def test_json_has_required_keys(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        import json

        from click.testing import CliRunner

        from cw.cli import main

        _stub_claude_version_ok(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--json"])
        data = json.loads(result.output)
        assert "version" in data
        assert "ok" in data
        assert "checks" in data
        assert "wedge_findings" in data

    def test_json_wedge_findings_structure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        import json

        from click.testing import CliRunner

        from cw.cli import main
        from cw.doctor import WedgeFinding

        _stub_claude_version_ok(monkeypatch)

        wf = WedgeFinding(
            wedge_class="wedge/task-running-no-session",
            session_id="abc",
            ticket_id="123",
            recipe="fix it",
            state_file="/tmp/x.json",
        )
        monkeypatch.setattr(
            "cw.cli.maintenance.run_doctor",
            lambda **_kw: __import__(
                "cw.doctor", fromlist=["DoctorReport"]
            ).DoctorReport(
                version="0.0.0",
                checks=[CheckResult("check-a", ok=True, detail="")],
                wedge_findings=[wf],
            ),
        )

        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--json"])
        data = json.loads(result.output)
        assert len(data["wedge_findings"]) == 1
        wfd = data["wedge_findings"][0]
        assert "wedge_class" in wfd
        assert "session_id" in wfd
        assert "ticket_id" in wfd
        assert "recipe" in wfd
        assert "state_file" in wfd

    def test_json_composes_with_reap(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        import json

        from click.testing import CliRunner

        from cw.cli import main

        _stub_claude_version_ok(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--json", "--reap"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert "ok" in data

    def test_exit_0_when_healthy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from click.testing import CliRunner

        from cw.cli import main

        _stub_claude_version_ok(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--json"])
        assert result.exit_code == 0

    def test_exit_1_when_checks_fail(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from click.testing import CliRunner

        from cw.cli import main

        monkeypatch.setattr(
            "cw.cli.maintenance.run_doctor",
            lambda **_kw: __import__(
                "cw.doctor", fromlist=["DoctorReport"]
            ).DoctorReport(
                version="0.0.0",
                checks=[CheckResult("check-fail", ok=False, detail="broken")],
            ),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--json"])
        assert result.exit_code == 1


class TestWedgeRegression:
    """Regression tests: existing checks unaffected, excluded classes absent."""

    def test_existing_linkage_checks_unaffected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.config import save_state
        from cw.doctor import run_doctor
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        _stub_claude_version_ok(monkeypatch)
        # Session with dangling worker — linkage/dangling-worker should fail
        session = Session(
            id="orch-reg",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worker_session_ids=["missing-worker-reg"],
        )
        save_state(CwState(sessions=[session]))
        report = run_doctor()
        dw = next(c for c in report.checks if c.name == "linkage/dangling-worker")
        assert not dw.ok
        # wedge_findings should be empty (no queue tasks RUNNING)
        assert report.wedge_findings == []

    def test_classes_5_6_not_present(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import run_doctor

        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        excluded = {
            "wedge/supervisor-says-done-cw-says-running",
            "wedge/cw-says-done-supervisor-says-alive",
        }
        for wf in report.wedge_findings:
            assert wf.wedge_class not in excluded


# ---------------------------------------------------------------------------
# _check_worktree_paths_sessions
# ---------------------------------------------------------------------------


class TestCheckWorktreePathsSessions:
    """Tests for _check_worktree_paths_sessions doctor check."""

    def test_none_state_returns_empty(self) -> None:
        from cw.doctor import _check_worktree_paths_sessions

        assert _check_worktree_paths_sessions(None) == []

    def test_empty_sessions_returns_summary_only(self) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState

        results = _check_worktree_paths_sessions(CwState(sessions=[]))
        assert len(results) == 1
        assert results[0].name == "worktree/summary"
        assert results[0].ok is True
        assert results[0].warn is False

    def test_all_paths_present_returns_summary_only(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        wt = tmp_path / "my-worktree"
        wt.mkdir()
        session = Session(
            id="aaa1",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=wt,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        names = [r.name for r in results]
        assert names == ["worktree/summary"]
        assert results[0].warn is False

    def test_missing_path_returns_warn_result_before_summary(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone"
        session = Session(
            id="bbb2",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        assert len(results) == 2
        warn_result = results[0]
        assert warn_result.name == "worktree/bbb2"
        assert warn_result.ok is True
        assert warn_result.warn is True
        assert "does not exist" in warn_result.detail
        assert results[1].name == "worktree/summary"

    def test_skip_null_worktree_path(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        session = Session(
            id="ccc3",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=None,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        assert len(results) == 1
        summary = results[0]
        assert summary.name == "worktree/summary"
        assert "0 sessions checked" in summary.detail

    def test_summary_counts_only_non_null_sessions(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        present = tmp_path / "present"
        present.mkdir()
        sessions = [
            Session(
                id="ddd4",
                name="client/impl",
                client="client",
                purpose=SessionPurpose.IMPL,
                status=SessionStatus.ACTIVE,
                workspace_path=tmp_path,
                worktree_path=present,
            ),
            Session(
                id="eee5",
                name="client/idea",
                client="client",
                purpose=SessionPurpose.IDEA,
                status=SessionStatus.ACTIVE,
                workspace_path=tmp_path,
                worktree_path=None,
            ),
        ]
        results = _check_worktree_paths_sessions(CwState(sessions=sessions))
        summary = results[-1]
        assert "1 sessions checked" in summary.detail
        assert "0 missing" in summary.detail

    def test_summary_detail_format_missing(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone2"
        session = Session(
            id="fff6",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        summary = results[-1]
        assert "1 sessions checked" in summary.detail
        assert "1 missing worktrees" in summary.detail

    def test_format_report_renders_summary_standard_format(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_worktree_paths_sessions, format_report
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        present = tmp_path / "wt"
        present.mkdir()
        session = Session(
            id="ggg7",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=present,
        )
        state = CwState(sessions=[session])
        results = _check_worktree_paths_sessions(state)
        report = DoctorReport(version="0.0.0", checks=list(results))
        rendered = format_report(report)
        assert "[OK] worktree/summary" in rendered

    def test_format_report_renders_missing_as_warn(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions, format_report
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone3"
        session = Session(
            id="hhh8",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        state = CwState(sessions=[session])
        results = _check_worktree_paths_sessions(state)
        report = DoctorReport(version="0.0.0", checks=list(results))
        rendered = format_report(report)
        assert "[WARN] worktree/hhh8" in rendered

    def test_run_doctor_includes_worktree_summary(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        from cw.config import save_state
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        _stub_claude_version_ok(monkeypatch)
        present = tmp_path / "wt2"
        present.mkdir()
        session = Session(
            id="iii9",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=present,
        )
        save_state(CwState(sessions=[session]))
        report = run_doctor()
        names = [c.name for c in report.checks]
        assert "worktree/summary" in names

    def test_completed_session_missing_worktree_no_warn(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone-completed"
        session = Session(
            id="jjj10",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.COMPLETED,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        warn_results = [r for r in results if r.warn]
        assert warn_results == []
        assert results[-1].name == "worktree/summary"

    def test_timed_out_session_missing_worktree_no_warn(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone-timed-out"
        session = Session(
            id="kkk11",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.TIMED_OUT,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        warn_results = [r for r in results if r.warn]
        assert warn_results == []
        assert results[-1].name == "worktree/summary"

    def test_active_session_missing_worktree_still_warns(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone-active"
        session = Session(
            id="lll12",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        results = _check_worktree_paths_sessions(CwState(sessions=[session]))
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert warn_results[0].name == "worktree/lll12"

    def test_mixed_terminal_missing_active_present_no_warn(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        present = tmp_path / "present"
        present.mkdir()
        missing = tmp_path / "gone"
        sessions = [
            Session(
                id="mmm13",
                name="client/impl",
                client="client",
                purpose=SessionPurpose.IMPL,
                status=SessionStatus.ACTIVE,
                workspace_path=tmp_path,
                worktree_path=present,
            ),
            Session(
                id="nnn14",
                name="client/idea",
                client="client",
                purpose=SessionPurpose.IDEA,
                status=SessionStatus.COMPLETED,
                workspace_path=tmp_path,
                worktree_path=missing,
            ),
        ]
        results = _check_worktree_paths_sessions(CwState(sessions=sessions))
        warn_results = [r for r in results if r.warn]
        assert warn_results == []

    def test_mixed_active_missing_and_terminal_missing_only_active_warns(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing_active = tmp_path / "gone-active"
        missing_completed = tmp_path / "gone-completed"
        sessions = [
            Session(
                id="ooo15",
                name="client/impl",
                client="client",
                purpose=SessionPurpose.IMPL,
                status=SessionStatus.ACTIVE,
                workspace_path=tmp_path,
                worktree_path=missing_active,
            ),
            Session(
                id="ppp16",
                name="client/idea",
                client="client",
                purpose=SessionPurpose.IDEA,
                status=SessionStatus.COMPLETED,
                workspace_path=tmp_path,
                worktree_path=missing_completed,
            ),
        ]
        results = _check_worktree_paths_sessions(CwState(sessions=sessions))
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert warn_results[0].name == "worktree/ooo15"

    def test_summary_counts_exclude_terminal_missing_from_warn_count(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_worktree_paths_sessions
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        present = tmp_path / "present"
        present.mkdir()
        missing_completed = tmp_path / "gone"
        sessions = [
            Session(
                id="qqq17",
                name="client/impl",
                client="client",
                purpose=SessionPurpose.IMPL,
                status=SessionStatus.ACTIVE,
                workspace_path=tmp_path,
                worktree_path=present,
            ),
            Session(
                id="rrr18",
                name="client/idea",
                client="client",
                purpose=SessionPurpose.IDEA,
                status=SessionStatus.COMPLETED,
                workspace_path=tmp_path,
                worktree_path=missing_completed,
            ),
        ]
        results = _check_worktree_paths_sessions(CwState(sessions=sessions))
        summary = results[-1]
        assert "0 missing worktrees" in summary.detail

    def test_format_report_no_warn_for_completed_session(self, tmp_path: Path) -> None:
        from cw.doctor import _check_worktree_paths_sessions, format_report
        from cw.models import CwState, Session, SessionPurpose, SessionStatus

        missing = tmp_path / "gone-completed2"
        session = Session(
            id="sss19",
            name="client/impl",
            client="client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.COMPLETED,
            workspace_path=tmp_path,
            worktree_path=missing,
        )
        state = CwState(sessions=[session])
        results = _check_worktree_paths_sessions(state)
        report = DoctorReport(version="0.0.0", checks=list(results))
        rendered = format_report(report)
        assert "[WARN] worktree/sss19" not in rendered


# ---------------------------------------------------------------------------
# TestCheckLoopHealth
# ---------------------------------------------------------------------------


class TestCheckLoopHealth:
    """Tests for _check_loop_health."""

    def _write_dispatch_tick_events(
        self,
        ticks: list[dict],  # type: ignore[type-arg]
        tmp_config_dir: Path,
    ) -> None:
        """Write DISPATCH_TICK events to the inbox for testing."""
        from cw.events import record_event
        from cw.models import OrchestratorEventType

        for tick in ticks:
            record_event(OrchestratorEventType.DISPATCH_TICK, tick)

    def test_stall_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """3 consecutive freshness_gate ticks with pending>0, running==0 → warn."""
        from cw.doctor import _check_loop_health
        from cw.models import DispatchSkipReason

        ticks = [
            {
                "client": "client-a",
                "pending": 1,
                "running": 0,
                "claimed": 0,
                "cap": 2,
                "skip_reason": DispatchSkipReason.FRESHNESS_GATE,
            }
        ] * 3
        self._write_dispatch_tick_events(ticks, tmp_config_dir)
        results = _check_loop_health()
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert "client-a" in warn_results[0].name
        assert "stalled" in warn_results[0].detail

    def test_healthy_no_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Ticks showing normal progress (no_pending) → no warn."""
        from cw.doctor import _check_loop_health
        from cw.models import DispatchSkipReason

        ticks = [
            {
                "client": "client-b",
                "pending": 0,
                "running": 0,
                "claimed": 0,
                "cap": 2,
                "skip_reason": DispatchSkipReason.NO_PENDING,
            }
        ] * 3
        self._write_dispatch_tick_events(ticks, tmp_config_dir)
        results = _check_loop_health()
        assert not any(r.warn for r in results)

    def test_fewer_than_n_events_no_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Fewer than 3 freshness_gate ticks → no warn (insufficient data)."""
        from cw.doctor import _check_loop_health
        from cw.models import DispatchSkipReason

        ticks = [
            {
                "client": "client-c",
                "pending": 2,
                "running": 0,
                "claimed": 0,
                "cap": 2,
                "skip_reason": DispatchSkipReason.FRESHNESS_GATE,
            }
        ] * 2
        self._write_dispatch_tick_events(ticks, tmp_config_dir)
        results = _check_loop_health()
        assert not any(r.warn for r in results)


# ---------------------------------------------------------------------------
# TestCheckTimedOutMerged
# ---------------------------------------------------------------------------


class TestCheckTimedOutMerged:
    """Tests for _check_timed_out_merged."""

    def _make_timed_out_session(
        self, tmp_path: Path, sid: str = "to-sess", *, client: str = "client-a"
    ) -> Session:
        """Return a TIMED_OUT DAEMON session with completed_at within 7 days."""
        from datetime import timedelta

        from cw.models import SessionStatus

        return _make_daemon_session(
            id=sid,
            name=f"{client}/auto-dev/{sid}",
            client=client,
            status=SessionStatus.TIMED_OUT,
            workspace_path=tmp_path,
            surface_ref=None,
            worktree_path=None,
            started_at=datetime.now(UTC),
            completed_at=datetime.now(UTC) - timedelta(days=1),
        )

    @staticmethod
    def _cwd_recorder() -> tuple[Callable[..., tuple[bool, bool]], list[Path | None]]:
        """A ``pr_is_merged_for_ticket`` stand-in that logs each ``cwd`` kwarg."""
        cwds: list[Path | None] = []

        def _record(*_args: object, **kwargs: object) -> tuple[bool, bool]:
            cwd = kwargs.get("cwd")
            assert cwd is None or isinstance(cwd, Path)
            cwds.append(cwd)
            return True, True

        return _record, cwds

    def test_gh_fallback_scoped_to_client_repo_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """Each session's gh fallback runs in its own client's repo (#2798)."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import ClientConfig, CwState

        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        clients = {
            "client-a": ClientConfig(
                name="client-a", workspace_path=repo_a, feature_branch_prefix="dev"
            ),
            "client-b": ClientConfig(
                name="client-b", workspace_path=repo_b, feature_branch_prefix="dev"
            ),
        }
        state = CwState(
            sessions=[
                self._make_timed_out_session(tmp_path, sid="to-a", client="client-a"),
                self._make_timed_out_session(tmp_path, sid="to-b", client="client-b"),
            ]
        )
        record, cwds = self._cwd_recorder()
        monkeypatch.setattr("cw.doctor.loop_health.pr_is_merged_for_ticket", record)

        results = _check_timed_out_merged(state, clients)

        assert cwds == [repo_a, repo_b]
        assert len([r for r in results if r.warn]) == 2

    def test_gh_fallback_cwd_none_without_clients(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """No clients.yaml at all (single-tenant) keeps the ambient cwd."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState

        state = CwState(sessions=[self._make_timed_out_session(tmp_path, sid="to-no")])
        record, cwds = self._cwd_recorder()
        monkeypatch.setattr("cw.doctor.loop_health.pr_is_merged_for_ticket", record)

        _check_timed_out_merged(state, {})

        assert cwds == [None]

    def test_gh_fallback_cwd_none_for_dangling_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """A populated clients dict lacking the session's client keeps cwd=None.

        Deliberate exception to ``_client_cwd``'s documented precondition: the
        check is warn-only, so it still runs (ambient cwd) instead of skipping.
        """
        from cw.doctor import _check_timed_out_merged
        from cw.models import ClientConfig, CwState

        clients = {
            "client-b": ClientConfig(
                name="client-b",
                workspace_path=tmp_path / "repo-b",
                feature_branch_prefix="dev",
            )
        }
        state = CwState(
            sessions=[
                self._make_timed_out_session(tmp_path, sid="to-d", client="client-a")
            ]
        )
        record, cwds = self._cwd_recorder()
        monkeypatch.setattr("cw.doctor.loop_health.pr_is_merged_for_ticket", record)

        results = _check_timed_out_merged(state, clients)

        assert cwds == [None]
        assert any(r.warn for r in results)

    def test_timed_out_merged_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """TIMED_OUT session + MERGED PR → warn=True."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState

        session = self._make_timed_out_session(tmp_path, sid="to-merged")
        state = CwState(sessions=[session])

        monkeypatch.setattr(
            "cw.doctor.loop_health.pr_is_merged_for_ticket",
            lambda *_args, **_kwargs: (True, True),
        )
        results = _check_timed_out_merged(state, {})
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert "to-merged" in warn_results[0].detail

    def test_timed_out_open_no_warn(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """TIMED_OUT session + OPEN PR → no warn."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState

        session = self._make_timed_out_session(tmp_path, sid="to-open")
        state = CwState(sessions=[session])

        monkeypatch.setattr(
            "cw.doctor.loop_health.pr_is_merged_for_ticket",
            lambda *_args, **_kwargs: (False, True),
        )
        results = _check_timed_out_merged(state, {})
        assert not any(r.warn for r in results)

    def test_user_origin_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """USER-origin TIMED_OUT sessions are ignored."""
        from datetime import timedelta

        from cw.doctor import _check_timed_out_merged
        from cw.models import (
            CwState,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )

        session = Session(
            id="user-to",
            name="client-a/auto-dev/user-to",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.TIMED_OUT,
            origin=SessionOrigin.USER,
            workspace_path=tmp_path,
            completed_at=datetime.now(UTC) - timedelta(days=1),
        )
        state = CwState(sessions=[session])
        results = _check_timed_out_merged(state, {})
        assert not any(r.warn for r in results)

    def test_old_completed_at_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """TIMED_OUT sessions older than lookback window are ignored."""
        from datetime import timedelta

        from cw.doctor import _check_timed_out_merged
        from cw.models import (
            CwState,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )

        session = Session(
            id="old-to",
            name="client-a/auto-dev/old-to",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.TIMED_OUT,
            origin=SessionOrigin.DAEMON,
            workspace_path=tmp_path,
            completed_at=datetime.now(UTC) - timedelta(days=30),
        )
        state = CwState(sessions=[session])
        results = _check_timed_out_merged(state, {})
        assert not any(r.warn for r in results)

    def test_no_branch_no_ticket_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """Session with no branch and unrecognised name format is skipped."""
        from datetime import timedelta

        from cw.doctor import _check_timed_out_merged
        from cw.models import (
            CwState,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )

        session = Session(
            id="no-branch",
            # name that ticket_id_for_session cannot parse (no auto-dev/ prefix)
            name="client-a/impl",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.TIMED_OUT,
            origin=SessionOrigin.DAEMON,
            workspace_path=tmp_path,
            completed_at=datetime.now(UTC) - timedelta(days=1),
            branch=None,
        )
        state = CwState(sessions=[session])
        results = _check_timed_out_merged(state, {})
        assert not any(r.warn for r in results)

    def test_fresh_merged_pr_state_warns_without_gh_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """GitHub #975: a matching task with a fresh MERGED pr_state warns
        without calling pr_is_merged_for_ticket."""
        from datetime import timedelta

        from cw.dev_queue import save_dev_queue
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState, DevQueueStore, PrState

        session = self._make_timed_out_session(tmp_path, sid="to-merged")
        state = CwState(sessions=[session])

        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="to-merged",
            client="client-a",
            pr_state=PrState(state="MERGED", hydrated_at=now - timedelta(seconds=10)),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        def _should_not_be_called(*_args: object, **_kwargs: object) -> object:
            msg = "pr_is_merged_for_ticket must not be called when pr_state is fresh"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.doctor.loop_health.pr_is_merged_for_ticket", _should_not_be_called
        )
        results = _check_timed_out_merged(state, {})
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert "to-merged" in warn_results[0].detail

    def test_fresh_non_merged_pr_state_no_warn_without_gh_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """GitHub #975: a matching task with a fresh non-MERGED pr_state does
        not warn and does not call pr_is_merged_for_ticket."""
        from datetime import timedelta

        from cw.dev_queue import save_dev_queue
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState, DevQueueStore, PrState

        session = self._make_timed_out_session(tmp_path, sid="to-open")
        state = CwState(sessions=[session])

        now = datetime.now(UTC)
        task = _make_ticket_task(
            ticket_id="to-open",
            client="client-a",
            pr_state=PrState(state="OPEN", hydrated_at=now - timedelta(seconds=10)),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        def _should_not_be_called(*_args: object, **_kwargs: object) -> object:
            msg = "pr_is_merged_for_ticket must not be called when pr_state is fresh"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.doctor.loop_health.pr_is_merged_for_ticket", _should_not_be_called
        )
        results = _check_timed_out_merged(state, {})
        assert not any(r.warn for r in results)

    def test_gh_unavailable_warns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """gh binary absent (gh_available=False) → single warn=True about gh missing."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState

        session = self._make_timed_out_session(tmp_path, sid="to-gh-missing")
        state = CwState(sessions=[session])

        monkeypatch.setattr(
            "cw.doctor.loop_health.pr_is_merged_for_ticket",
            lambda *_args, **_kwargs: (None, False),
        )
        results = _check_timed_out_merged(state, {})
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert "gh unavailable" in warn_results[0].detail

    def test_subprocess_timeout_skipped(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """Transient gh error (merged=None, gh_available=True) is silently swallowed."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState

        session = self._make_timed_out_session(tmp_path, sid="to-timeout")
        state = CwState(sessions=[session])

        monkeypatch.setattr(
            "cw.doctor.loop_health.pr_is_merged_for_ticket",
            lambda *_args, **_kwargs: (None, True),
        )
        results = _check_timed_out_merged(state, {})
        assert not any(r.warn for r in results)

    def test_custom_prefix_branch_key_used(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """feature_branch_prefix='feat' → branch='feat/<ticket>' passed to gh check."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import ClientConfig, CwState

        session = self._make_timed_out_session(tmp_path, sid="to-custom-prefix")
        state = CwState(sessions=[session])
        clients = {
            "client-a": ClientConfig(
                name="client-a",
                workspace_path=tmp_path,
                feature_branch_prefix="feat",
            )
        }

        captured_branch: list[str] = []

        def _capture(*_args: object, **kwargs: object) -> tuple[bool, bool]:
            branch = kwargs.get("branch", "")
            captured_branch.append(str(branch))
            return True, True

        monkeypatch.setattr("cw.doctor.loop_health.pr_is_merged_for_ticket", _capture)

        results = _check_timed_out_merged(state, clients)

        assert captured_branch == ["feat/to-custom-prefix"]
        assert any(r.warn for r in results)

    def test_default_prefix_when_client_absent(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        tmp_config_dir: Path,
    ) -> None:
        """Client absent from clients dict → fallback branch='dev/<ticket>'."""
        from cw.doctor import _check_timed_out_merged
        from cw.models import CwState

        session = self._make_timed_out_session(tmp_path, sid="to-absent-client")
        state = CwState(sessions=[session])

        captured_branch: list[str] = []

        def _capture(*_args: object, **kwargs: object) -> tuple[bool, bool]:
            branch = kwargs.get("branch", "")
            captured_branch.append(str(branch))
            return False, True

        monkeypatch.setattr("cw.doctor.loop_health.pr_is_merged_for_ticket", _capture)

        results = _check_timed_out_merged(state, {})

        assert captured_branch == ["dev/to-absent-client"]
        assert not any(r.warn for r in results)


# ---------------------------------------------------------------------------
# _check_cw_version: installed-vs-source version drift detector
# ---------------------------------------------------------------------------


class TestCheckCwVersion:
    """Direct tests for _check_cw_version via monkeypatched importlib.metadata."""

    def _patch_dist(
        self,
        monkeypatch: pytest.MonkeyPatch,
        direct_url_text: str | None,
    ) -> None:
        import importlib.metadata

        class FakeDist:
            def read_text(self, filename: str) -> str | None:
                if filename == "direct_url.json":
                    return direct_url_text
                return None

        monkeypatch.setattr(importlib.metadata, "distribution", lambda _pkg: FakeDist())

    def test_package_not_found_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PackageNotFoundError → ok=True, warn=False (registry/unknown install)."""
        import importlib.metadata

        from cw.doctor import _check_cw_version

        def _raise(_pkg: str) -> object:
            raise importlib.metadata.PackageNotFoundError(_pkg)

        monkeypatch.setattr(importlib.metadata, "distribution", _raise)
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is False
        assert "registry" in result.detail

    def test_registry_install_no_direct_url_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """direct_url.json absent (None) → ok=True, warn=False."""
        from cw.doctor import _check_cw_version

        self._patch_dist(monkeypatch, direct_url_text=None)
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is False

    def test_registry_install_https_url_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """direct_url.json with https:// URL → ok=True, warn=False."""
        import json

        from cw.doctor import _check_cw_version

        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps(
                {
                    "url": "https://files.pythonhosted.org/packages/claude-workspace-0.14.2.tar.gz"
                }
            ),
        )
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is False

    def test_stale_source_path_warns_with_reinstall(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Non-existent source path → ok=True, warn=True, detail names path."""
        import json

        from cw.doctor import _CW_REINSTALL_CMD, _check_cw_version

        missing_path = "/nonexistent/path/to/claude-workspace"
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{missing_path}"}),
        )
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is True
        assert missing_path in result.detail
        assert _CW_REINSTALL_CMD in result.detail

    def test_missing_pyproject_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Source path exists but pyproject.toml missing → ok=True, warn=True."""
        import json

        from cw.doctor import _check_cw_version

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is True

    def test_installed_behind_source_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """installed 0.13.0 < source 0.14.2 → ok=True, warn=True with reinstall cmd."""
        import importlib.metadata
        import json

        from cw.doctor import _CW_REINSTALL_CMD, _check_cw_version

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
        )
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.13.0")
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is True
        assert "0.13.0" in result.detail
        assert "0.14.2" in result.detail
        assert _CW_REINSTALL_CMD in result.detail

    def test_installed_matches_source_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """installed 0.14.2 == source 0.14.2 → ok=True, warn=False."""
        import importlib.metadata
        import json

        from cw.doctor import _check_cw_version

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
        )
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.14.2")
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is False

    def test_installed_ahead_of_source_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """installed 0.14.3 > source 0.14.2 → ok=True, warn=False (dev scenario)."""
        import importlib.metadata
        import json

        from cw.doctor import _check_cw_version

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
        )
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.14.3")
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is False

    def test_invalid_json_in_direct_url_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed direct_url.json → ok=True, warn=False (silent skip)."""
        from cw.doctor import _check_cw_version

        self._patch_dist(monkeypatch, direct_url_text="not-valid-json{")
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is False

    def test_unparseable_version_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Non-numeric version strings → ok=True, warn=True with 'could not compare'."""
        import importlib.metadata
        import json

        from cw.doctor import _check_cw_version

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.dev1"\n'
        )
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        # "0.14.dev1" → 3 parts but "dev1" is non-numeric → ValueError in _parse_version
        monkeypatch.setattr(importlib.metadata, "version", lambda _pkg: "0.14.dev1")
        result = _check_cw_version()
        assert result.ok is True
        assert result.warn is True
        assert "could not compare" in result.detail

    def test_check_included_in_run_doctor(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """_check_cw_version is wired into run_doctor output."""
        from cw.doctor import _CW_VERSION_CHECK_NAME, run_doctor

        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        check_names = [c.name for c in report.checks]
        assert _CW_VERSION_CHECK_NAME in check_names


class TestCheckCwDeps:
    """Direct tests for _check_cw_deps via monkeypatched importlib.metadata."""

    def _patch_dist(
        self,
        monkeypatch: pytest.MonkeyPatch,
        direct_url_text: str | None,
    ) -> None:
        import importlib.metadata

        class FakeDist:
            def read_text(self, filename: str) -> str | None:
                if filename == "direct_url.json":
                    return direct_url_text
                return None

        monkeypatch.setattr(importlib.metadata, "distribution", lambda _pkg: FakeDist())

    def test_package_not_found_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PackageNotFoundError → ok=True, warn=False (registry/unknown install)."""
        import importlib.metadata

        from cw.doctor import _check_cw_deps

        def _raise(_pkg: str) -> object:
            raise importlib.metadata.PackageNotFoundError(_pkg)

        monkeypatch.setattr(importlib.metadata, "distribution", _raise)
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is False
        assert "registry" in result.detail

    def test_registry_install_no_direct_url_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """direct_url.json absent (None) → ok=True, warn=False."""
        from cw.doctor import _check_cw_deps

        self._patch_dist(monkeypatch, direct_url_text=None)
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is False

    def test_registry_install_https_url_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """direct_url.json with https:// URL → ok=True, warn=False."""
        import json

        from cw.doctor import _check_cw_deps

        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps(
                {
                    "url": "https://files.pythonhosted.org/packages/claude-workspace-0.14.2.tar.gz"
                }
            ),
        )
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is False

    def test_invalid_json_in_direct_url_skips_silently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Malformed direct_url.json → ok=True, warn=False (silent skip)."""
        from cw.doctor import _check_cw_deps

        self._patch_dist(monkeypatch, direct_url_text="not-valid-json{")
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is False

    def test_stale_source_path_warns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Non-existent source path → ok=True, warn=True, detail names path."""
        import json

        from cw.doctor import _check_cw_deps

        missing_path = "/nonexistent/path/to/claude-workspace"
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{missing_path}"}),
        )
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is True
        assert missing_path in result.detail

    def test_missing_dependencies_key_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """pyproject.toml with no [project.dependencies] → ok=True, warn=True."""
        import json

        from cw.doctor import _check_cw_deps

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        pyproject_path = source_dir / "pyproject.toml"
        pyproject_path.write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
        )
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is True
        assert str(pyproject_path) in result.detail

    def test_malformed_dependencies_not_a_list_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """dependencies = "not-a-list" (wrong TOML type) → ok=True, warn=True.

        A TOML string is character-iterable in Python, so the implementation
        must explicitly guard with isinstance(..., list) before iterating —
        otherwise this would silently iterate over characters instead of
        warning.
        """
        import json

        from cw.doctor import _check_cw_deps

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
            'dependencies = "not-a-list"\n'
        )
        self._patch_dist(
            monkeypatch,
            direct_url_text=json.dumps({"url": f"file://{source_dir}"}),
        )
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is True

    def test_all_dependencies_present_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Every declared dep resolves via importlib.metadata → ok=True, warn=False."""
        import importlib.metadata
        import json

        from cw.doctor import _CW_PACKAGE_NAME, _check_cw_deps

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
            'dependencies = ["fakepkgone>=1.0", "fakepkgtwo>=2.0"]\n'
        )
        direct_url_text = json.dumps({"url": f"file://{source_dir}"})

        class FakeDist:
            def read_text(self, filename: str) -> str | None:
                if filename == "direct_url.json":
                    return direct_url_text
                return None

        def _dispatch(pkg: str) -> object:
            if pkg == _CW_PACKAGE_NAME:
                return FakeDist()
            return object()

        monkeypatch.setattr(importlib.metadata, "distribution", _dispatch)
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is False
        assert result.detail == "2 declared dependencies all installed"

    def test_non_string_dependency_entry_skipped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A non-string dependencies entry is skipped, not crashed on."""
        import importlib.metadata
        import json

        from cw.doctor import _CW_PACKAGE_NAME, _check_cw_deps

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
            "dependencies = [1, 2]\n"
        )
        direct_url_text = json.dumps({"url": f"file://{source_dir}"})

        class FakeDist:
            def read_text(self, filename: str) -> str | None:
                if filename == "direct_url.json":
                    return direct_url_text
                return None

        def _dispatch(pkg: str) -> object:
            if pkg == _CW_PACKAGE_NAME:
                return FakeDist()
            return object()

        monkeypatch.setattr(importlib.metadata, "distribution", _dispatch)
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is False
        assert result.detail == "2 declared dependencies all installed"

    def test_one_missing_dependency_warns_and_names_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """One declared dependency is missing → ok=True, warn=True, names it."""
        import importlib.metadata
        import json

        from cw.doctor import _CW_PACKAGE_NAME, _CW_REINSTALL_CMD, _check_cw_deps

        source_dir = tmp_path / "claude-workspace"
        source_dir.mkdir()
        (source_dir / "pyproject.toml").write_text(
            '[project]\nname = "claude-workspace"\nversion = "0.14.2"\n'
            'dependencies = ["fakepkgone>=1.0", "fakepkgtwo>=2.0"]\n'
        )
        direct_url_text = json.dumps({"url": f"file://{source_dir}"})
        missing_names = {"fakepkgtwo"}

        class FakeDist:
            def read_text(self, filename: str) -> str | None:
                if filename == "direct_url.json":
                    return direct_url_text
                return None

        def _dispatch(pkg: str) -> object:
            if pkg == _CW_PACKAGE_NAME:
                return FakeDist()
            if pkg in missing_names:
                raise importlib.metadata.PackageNotFoundError(pkg)
            return object()

        monkeypatch.setattr(importlib.metadata, "distribution", _dispatch)
        result = _check_cw_deps()
        assert result.ok is True
        assert result.warn is True
        assert "fakepkgtwo" in result.detail
        assert _CW_REINSTALL_CMD in result.detail

    def test_dependency_with_extras_and_markers_parses_name(self) -> None:
        """_dep_distribution_name strips version specifiers and markers."""
        from cw.doctor import _dep_distribution_name

        cases = {
            "psutil>=6.0": "psutil",
            "ruamel.yaml>=0.18.6": "ruamel.yaml",
            "click": "click",
            "foo; sys_platform=='win32'": "foo",
        }
        for entry, expected in cases.items():
            assert _dep_distribution_name(entry) == expected

    def test_check_included_in_run_doctor(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """_check_cw_deps is wired into run_doctor output."""
        from cw.doctor import _CW_DEPS_CHECK_NAME, run_doctor

        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        check_names = [c.name for c in report.checks]
        assert _CW_DEPS_CHECK_NAME in check_names


# ---------------------------------------------------------------------------
# _reap_session_by_selector tests (GitHub #555)
# ---------------------------------------------------------------------------


class TestReapSessionBySelector:
    """_reap_session_by_selector reaps a single session by exact id or exact name."""

    def test_bounded_flag_is_forwarded_to_sessions_lock(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Default waits the lock out (bounded=False); bounded=True opts in (#2491)."""
        import contextlib
        from collections.abc import Iterator

        from cw.doctor import _reap_session_by_selector, loop_health

        seen: list[bool] = []
        real_sessions_lock = loop_health.sessions_lock

        @contextlib.contextmanager
        def _spy(*, bounded: bool = False) -> Iterator[None]:
            seen.append(bounded)
            with real_sessions_lock(bounded=bounded):
                yield

        monkeypatch.setattr(loop_health, "sessions_lock", _spy)

        assert _reap_session_by_selector("no-such-session") is False
        assert _reap_session_by_selector("no-such-session", bounded=True) is False

        assert seen == [False, True]

    def test_bounded_reap_times_out_on_a_held_lock(
        self,
        held_sessions_lock: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """bounded=True raises on contention without touching state (#2491)."""
        from cw._flock import SESSIONS_LOCK_TIMEOUT_ENV
        from cw.doctor import _reap_session_by_selector
        from cw.exceptions import SessionsLockTimeoutError

        monkeypatch.setenv(SESSIONS_LOCK_TIMEOUT_ENV, "0.05")

        with pytest.raises(SessionsLockTimeoutError) as exc_info:
            _reap_session_by_selector("any-session", bounded=True)

        assert exc_info.value.lock_path == held_sessions_lock

    def test_reap_session_by_id_active(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Selector matching session.id → session set COMPLETED, task reverted."""
        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CompletionReason,
            CwState,
            DevQueueStore,
            QueueItemStatus,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        from cw.models import Session

        sess = Session(
            id="abcd1234",
            name="client-a/auto-dev/my-ticket",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
        )
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="my-ticket",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="abcd1234",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = _reap_session_by_selector("abcd1234")

        assert result is True
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "abcd1234")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.USER
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "my-ticket")
        assert t.status == QueueItemStatus.PENDING

    def test_reap_session_by_name_active(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Selector matching session.name → session set COMPLETED."""
        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        from cw.models import Session

        sess = Session(
            id="eeee5555",
            name="client-b/auto-dev/ticket-x",
            client="client-b",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
        )
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="ticket-x",
            client="client-b",
            status=QueueItemStatus.RUNNING,
            session_id="eeee5555",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = _reap_session_by_selector("client-b/auto-dev/ticket-x")

        assert result is True
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "eeee5555")
        assert updated.status == SessionStatus.COMPLETED
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "ticket-x")
        assert t.status == QueueItemStatus.PENDING

    def test_reap_session_duplicate_running_rows_only_session_matched_row_reverts(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2219: two RUNNING rows for one (ticket_id, client) -- only the row
        owned by the reaped session reverts; the sibling (e.g. a concurrent
        respawn's row) stays RUNNING with its session_id intact, even though
        it sits first in the store."""
        from datetime import UTC, datetime, timedelta

        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        target = Session(
            id="dup12345",
            name="client-a/auto-dev/dup-ticket",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
        )
        save_state(CwState(sessions=[target]))
        earlier = datetime(2026, 1, 1, tzinfo=UTC)
        row_b = TicketTask(
            ticket_id="dup-ticket",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="some-other-session",
            created_at=earlier,
        )
        row_a = TicketTask(
            ticket_id="dup-ticket",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=target.id,
            created_at=earlier + timedelta(days=1),
        )
        save_dev_queue(DevQueueStore(tasks=[row_b, row_a]))
        row_b_before = load_dev_queue().tasks[0].model_dump()

        result = _reap_session_by_selector(target.id)

        assert result is True
        stored = {t.created_at: t for t in load_dev_queue().tasks}
        assert stored[row_a.created_at].status == QueueItemStatus.PENDING
        assert stored[row_a.created_at].session_id is None
        assert stored[row_b.created_at].model_dump() == row_b_before

    def test_reap_session_not_found_returns_false(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """Non-matching selector → returns False, no state mutation."""
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import CwState, DevQueueStore

        save_state(CwState(sessions=[]))
        save_dev_queue(DevQueueStore(tasks=[]))

        result = _reap_session_by_selector("no-such-session")

        assert result is False

    def test_reap_session_already_terminal_returns_true(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Already-COMPLETED session → idempotent, returns True."""
        from cw.config import load_state, save_state
        from cw.dev_queue import save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CwState,
            DevQueueStore,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )

        sess = Session(
            id="done-sess",
            name="client-a/done-sess",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.COMPLETED,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(DevQueueStore(tasks=[]))

        result = _reap_session_by_selector("done-sess")

        assert result is True
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "done-sess")
        # Status unchanged
        assert updated.status == SessionStatus.COMPLETED

    def test_reap_session_signal_only_policy_still_reaps(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Targeted reap works under signal_only policy (AC2)."""
        from cw.config import load_state, save_state
        from cw.dev_queue import save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CompletionReason,
            CwState,
            DevQueueStore,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )
        # No need to stub load_orchestrator_config — _reap_session_by_selector
        # bypasses reap_policy entirely (that's the AC2 invariant being tested).

        sess = Session(
            id="sig-sess",
            name="client-a/auto-dev/sig-ticket",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(DevQueueStore(tasks=[]))

        result = _reap_session_by_selector("sig-sess")

        assert result is True
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "sig-sess")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.USER

    def test_reap_session_backgrounded_gets_reaped(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """BACKGROUNDED session is treated as live and gets reaped."""
        from cw.config import load_state, save_state
        from cw.dev_queue import save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CompletionReason,
            CwState,
            DevQueueStore,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        sess = Session(
            id="bg-sess",
            name="client-a/auto-dev/bg-ticket",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.BACKGROUNDED,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(DevQueueStore(tasks=[]))

        result = _reap_session_by_selector("bg-sess")

        assert result is True
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "bg-sess")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.USER

    def test_reap_session_emits_authorized_event(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reaped active session emits SESSION_REAP_AUTHORIZED on the event bus."""
        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.events import read_events
        from cw.models import (
            CompletionReason,
            CwState,
            DevQueueStore,
            OrchestratorEventType,
            QueueItemStatus,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
            TicketTask,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        sess = Session(
            id="audit-sess",
            name="client-a/auto-dev/audit-ticket",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
        )
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="audit-ticket",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="audit-sess",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = _reap_session_by_selector(
            "audit-sess",
            authority="orchestrate-run",
            lane="impl",
            proposed_action="revert_task",
            correlation_id="corr-abc",
        )

        assert result is True
        events = read_events(
            consumer="test-reap-audit-603",
            event_types=[OrchestratorEventType.SESSION_REAP_AUTHORIZED],
        )
        assert len(events) == 1, (
            f"Expected 1 SESSION_REAP_AUTHORIZED event, got {events}"
        )
        payload = events[0].payload
        assert payload["session_id"] == "audit-sess"
        assert payload["session_name"] == "client-a/auto-dev/audit-ticket"
        assert payload["client"] == "client-a"
        assert payload["ticket_id"] == "audit-ticket"
        assert payload["authority"] == "orchestrate-run"
        assert payload["lane"] == "impl"
        assert payload["proposed_action"] == "revert_task"
        assert "session_status_completed" in payload["mutations"]
        assert events[0].correlation_id == "corr-abc"
        # Task must be reverted to PENDING
        queue = load_dev_queue()
        reverted = next(t for t in queue.tasks if t.ticket_id == "audit-ticket")
        assert reverted.status == QueueItemStatus.PENDING
        # Session must be COMPLETED
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "audit-sess")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.USER

    def test_reap_session_already_terminal_emits_no_event(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Already-terminal session returns True but emits no audit event."""
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.events import read_events
        from cw.models import (
            CwState,
            DevQueueStore,
            OrchestratorEventType,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        sess = Session(
            id="term-sess",
            name="client-a/auto-dev/term-ticket",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.COMPLETED,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
        )
        save_state(CwState(sessions=[sess]))
        save_dev_queue(DevQueueStore(tasks=[]))

        result = _reap_session_by_selector("term-sess")

        assert result is True
        events = read_events(
            consumer="test-reap-terminal-603",
            event_types=[OrchestratorEventType.SESSION_REAP_AUTHORIZED],
        )
        assert len(events) == 0, (
            f"Expected no SESSION_REAP_AUTHORIZED for terminal session, got {events}"
        )


class TestCheckProjectConfigs:
    """_check_project_configs validates each client's .claude/project-config.yaml."""

    def _write_config(self, root: Path, system: str) -> None:
        cfg_dir = root / ".claude"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "project-config.yaml").write_text(
            f"tracking:\n  primary:\n    system: {system}\n", encoding="utf-8"
        )

    def _client(self, root: Path) -> ClientConfig:
        from cw.models import ClientConfig

        return ClientConfig(name="client-a", workspace_path=root)

    def test_github_issues_with_gh_present_is_ok(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_project_configs

        monkeypatch.setattr("cw.doctor.config_checks._gh_on_path", lambda: True)
        self._write_config(tmp_path, "github-issues")
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert len(results) == 1
        assert results[0].ok is True
        assert results[0].warn is False

    def test_github_issues_without_gh_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_project_configs

        monkeypatch.setattr("cw.doctor.config_checks._gh_on_path", lambda: False)
        self._write_config(tmp_path, "github-issues")
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is True
        assert results[0].warn is True
        assert "gh" in results[0].detail

    def test_linear_system_is_recognized(self, tmp_path: Path) -> None:
        from cw.doctor import _check_project_configs

        self._write_config(tmp_path, "linear")
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is True
        assert "linear" in results[0].detail.lower()

    def test_unrecognized_system_fails(self, tmp_path: Path) -> None:
        from cw.doctor import _check_project_configs

        self._write_config(tmp_path, "jira")
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is False
        assert "jira" in results[0].detail

    def test_an_unrecognized_tracker_says_settles_live_in_the_cw_store(
        self, tmp_path: Path
    ) -> None:
        """#2701: a non-GitHub tracker reads no marker; the row is the record."""
        from cw.doctor import _check_project_configs
        from cw.doctor.config_checks import CW_STORE_SETTLE_NOTE

        self._write_config(tmp_path, "jira")
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is False
        assert CW_STORE_SETTLE_NOTE in results[0].detail

    def test_a_missing_system_key_says_settles_live_in_the_cw_store(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_project_configs
        from cw.doctor.config_checks import CW_STORE_SETTLE_NOTE

        cfg_dir = tmp_path / ".claude"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "project-config.yaml").write_text(
            "tracking:\n  primary: {}\n", encoding="utf-8"
        )
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is False
        assert "None" in results[0].detail
        assert CW_STORE_SETTLE_NOTE in results[0].detail

    def test_the_linear_info_line_says_settles_live_in_the_cw_store(
        self, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_project_configs
        from cw.doctor.config_checks import CW_STORE_SETTLE_NOTE

        self._write_config(tmp_path, "linear")
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is True
        assert CW_STORE_SETTLE_NOTE in results[0].detail
        assert "requires Linear MCP reachable in worker" in results[0].detail

    def test_the_cw_store_note_names_the_full_settle_command(self) -> None:
        from cw.doctor.config_checks import CW_STORE_SETTLE_NOTE

        assert (
            "cw review settle <payload> --reason '<why>' --ticket <ID> -c <client>"
        ) in CW_STORE_SETTLE_NOTE

    def test_missing_file_warns_legacy_linear_default(self, tmp_path: Path) -> None:
        # An absent project-config.yaml means the worker falls back to the
        # legacy Linear MCP default, which stalls headless on OAuth — the warn
        # must name that risk and recommend pinning, NOT claim a github default.
        from cw.doctor import _check_project_configs

        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is True
        assert results[0].warn is True
        detail = results[0].detail.lower()
        assert "linear" in detail
        assert "pin" in detail
        # #2701: the absent-file WARN is unchanged; it carries no settle note.
        assert "cw store" not in detail

    def test_malformed_yaml_fails(self, tmp_path: Path) -> None:
        from cw.doctor import _check_project_configs

        cfg_dir = tmp_path / ".claude"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "project-config.yaml").write_text(
            "tracking: [unclosed\n", encoding="utf-8"
        )
        results = _check_project_configs({"client-a": self._client(tmp_path)})
        assert results[0].ok is False

    def test_repo_path_wins_over_workspace_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_project_configs
        from cw.models import ClientConfig

        monkeypatch.setattr("cw.doctor.config_checks._gh_on_path", lambda: True)
        repo = tmp_path / "repo"
        worktree = tmp_path / "wt"
        repo.mkdir()
        worktree.mkdir()
        self._write_config(repo, "github-issues")
        client = ClientConfig(
            name="client-a",
            workspace_path=worktree,
            repo_path=repo,
            branch="dev/x",
        )
        results = _check_project_configs({"client-a": client})
        assert results[0].ok is True

    def test_empty_clients_yields_no_results(self) -> None:
        from cw.doctor import _check_project_configs

        assert _check_project_configs({}) == []

    def test_run_doctor_includes_project_config_check(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        monkeypatch.setattr("cw.doctor.config_checks._gh_on_path", lambda: True)
        self._write_config(tmp_path, "github-issues")
        monkeypatch.setattr(
            "cw.doctor._deps.load_clients",
            lambda: {"client-a": self._client(tmp_path)},
        )
        report = run_doctor()
        names = [c.name for c in report.checks]
        assert "project-config/client-a" in names
        assert report.ok

    def test_run_doctor_includes_agent_spec_drift_checks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        from cw.models import ClientConfig

        _stub_claude_version_ok(monkeypatch)
        client = ClientConfig(name="client-a", workspace_path=tmp_path)
        monkeypatch.setattr(
            "cw.doctor._deps.load_clients", lambda: {"client-a": client}
        )
        report = run_doctor()
        names = [c.name for c in report.checks]
        assert "agent-spec-drift/client-a" in names

    def test_run_doctor_includes_codex_fix_loop_checks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        from cw.config import orchestrator_config_file
        from cw.models import (
            CODEX_BACKEND,
            ClientConfig,
            Stage,
            StageExecutorConfig,
            StagePipelineConfig,
        )

        _stub_claude_version_ok(monkeypatch)
        pipeline = StagePipelineConfig(
            executors={Stage.REVIEW: StageExecutorConfig(backend=CODEX_BACKEND)}
        )
        client = ClientConfig(
            name="client-a", workspace_path=tmp_path, pipeline=pipeline
        )
        monkeypatch.setattr(
            "cw.doctor._deps.load_clients", lambda: {"client-a": client}
        )
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_text(
            "default_codex_fix_loop_enabled: true\n", encoding="utf-8"
        )

        report = run_doctor()

        (check,) = [c for c in report.checks if c.name.startswith("codex-fix-loop")]
        assert check.name == "codex-fix-loop/client-a/default"
        assert check.ok is True
        assert check.warn is True
        assert report.ok is True
        assert report.clean is False

    @pytest.mark.parametrize(
        ("convergence", "backend"),
        [
            ("clean", "some-future-backend"),
            ("clean", "opencode"),
            ("blocking", "opencode"),
        ],
        ids=["clean-unrecognized", "clean-opencode", "blocking-opencode"],
    )
    def test_run_doctor_includes_review_convergence_checks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
        convergence: str,
        backend: str,
    ) -> None:
        """A clean unrecognized-backend lane FAILs doctor (#2797), a clean
        opencode lane is OK (#2806), and a blocking lane adds nothing.
        """
        from cw.models import (
            OPENCODE_BACKEND,
            ClientConfig,
            Stage,
            StageExecutorConfig,
            StagePipelineConfig,
        )
        from cw.models.client import ReviewConfig

        _stub_claude_version_ok(monkeypatch)
        pipeline = StagePipelineConfig(
            executors={Stage.REVIEW: StageExecutorConfig(backend=backend)}
        )
        client = ClientConfig(
            name="client-a",
            workspace_path=tmp_path,
            pipeline=pipeline,
            review=ReviewConfig.model_validate({"convergence": convergence}),
        )
        monkeypatch.setattr(
            "cw.doctor._deps.load_clients", lambda: {"client-a": client}
        )

        report = run_doctor()

        checks = [c for c in report.checks if c.name.startswith("review-convergence")]
        if convergence == "blocking":
            assert checks == []
            return
        (check,) = checks
        assert check.name == "review-convergence/client-a/default"
        if backend == "some-future-backend":
            assert check.ok is False
            assert report.ok is False
            return
        assert backend == OPENCODE_BACKEND
        assert check.ok is True
        assert "confirm backend claude" in check.detail

    def test_run_doctor_warns_an_all_codex_lane_through_review_convergence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """A clean all-codex client WARNs about the confirm default (#3064), the
        report stays ok and not clean, and a claude-native client adds nothing.

        The WARN moved from the retired ``all-codex-lane`` check onto the
        lane's ``review-convergence`` row (RFC 0019 H2b, #3744).
        """
        from cw.models import (
            CLAUDE_NATIVE_BACKEND,
            CODEX_BACKEND,
            ClientConfig,
            Stage,
            StageExecutorConfig,
            StagePipelineConfig,
        )
        from cw.models.client import ReviewConfig

        _stub_claude_version_ok(monkeypatch)
        codex = {
            stage: StageExecutorConfig(backend=CODEX_BACKEND)
            for stage in (Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE)
        }
        all_codex = ClientConfig(
            name="client-a",
            workspace_path=tmp_path,
            pipeline=StagePipelineConfig(executors=codex),
            review=ReviewConfig.model_validate({"convergence": "clean"}),
        )
        claude = ClientConfig(
            name="client-b",
            workspace_path=tmp_path,
            pipeline=StagePipelineConfig(
                executors={
                    Stage.REVIEW: StageExecutorConfig(backend=CLAUDE_NATIVE_BACKEND)
                }
            ),
            review=ReviewConfig.model_validate({"convergence": "clean"}),
        )
        monkeypatch.setattr(
            "cw.doctor._deps.load_clients",
            lambda: {"client-a": all_codex, "client-b": claude},
        )

        report = run_doctor()

        assert not [c for c in report.checks if c.name.startswith("all-codex-lane")]
        checks = [
            c
            for c in report.checks
            if c.name.startswith("review-convergence/") and c.warn
        ]
        assert [c.name for c in checks] == ["review-convergence/client-a/default"]
        (check,) = checks
        assert check.ok is True
        assert "all-codex lane" in check.detail
        assert report.ok is True
        assert report.clean is False

    def _write_clean_review_lane(self, tmp_path: Path, backend: str) -> None:
        from tests._clients_yaml import ClientSpec, executor_backend_extra

        extra = {
            **executor_backend_extra("review", backend),
            "review": {"convergence": "clean"},
        }
        write_clients_yaml(
            ClientSpec("client-a", tmp_path / "ws", extra=extra),
            ensure_workspaces=True,
        )

    def test_cli_doctor_fails_on_a_clean_unrecognized_backend_review_lane(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """#2797: a clean unrecognized-backend lane's FAIL reaches ``cw doctor``."""
        _stub_claude_version_ok(monkeypatch)
        self._write_clean_review_lane(tmp_path, "some-future-backend")

        result = CliRunner().invoke(main, ["doctor"])

        assert "[FAIL] review-convergence/client-a/default" in result.output
        assert result.exit_code != 0

    def test_cli_doctor_passes_a_clean_opencode_review_lane(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """#2806: a clean opencode lane is ``[OK]`` (other checks may still fail)."""
        _stub_claude_version_ok(monkeypatch)
        self._write_clean_review_lane(tmp_path, "opencode")

        result = CliRunner().invoke(main, ["doctor"])

        assert "[OK] review-convergence/client-a/default" in result.output
        assert "[FAIL] review-convergence" not in result.output

    def test_gh_on_path_true_when_which_resolves(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _gh_on_path

        monkeypatch.setattr(
            "cw.doctor.config_checks.shutil.which", lambda _n: "/usr/bin/gh"
        )
        assert _gh_on_path() is True

    def test_gh_on_path_false_when_which_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _gh_on_path

        monkeypatch.setattr("cw.doctor.config_checks.shutil.which", lambda _n: None)
        assert _gh_on_path() is False

    def test_tracker_system_non_dict_returns_none(self) -> None:
        from cw.doctor import _tracker_system

        assert _tracker_system("not-a-mapping") is None

    def test_tracker_system_tracking_not_dict_returns_none(self) -> None:
        from cw.doctor import _tracker_system

        assert _tracker_system({"tracking": "x"}) is None

    def test_tracker_system_primary_not_dict_returns_none(self) -> None:
        from cw.doctor import _tracker_system

        assert _tracker_system({"tracking": {"primary": "x"}}) is None

    def test_tracker_system_extracts_value(self) -> None:
        from cw.doctor import _tracker_system

        assert _tracker_system({"tracking": {"primary": {"system": "linear"}}}) == (
            "linear"
        )

    def test_run_doctor_degrades_when_load_clients_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        from cw.exceptions import CwError

        _stub_claude_version_ok(monkeypatch)

        def _raise() -> dict[str, object]:
            msg = "clients.yaml unreadable"
            raise CwError(msg)

        monkeypatch.setattr("cw.doctor._deps.load_clients", _raise)
        report = run_doctor()
        names = [c.name for c in report.checks]
        assert not any(n.startswith("project-config/") for n in names)


class TestCheckReviewStrategy:
    """_check_review_strategy warns (never hard-fails) on a misconfigured
    review_strategy block in .claude/project-config.yaml (RFC 0010 P4, #1099)."""

    def _write(self, root: Path, body: str) -> None:
        cfg_dir = root / ".claude"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "project-config.yaml").write_text(body, encoding="utf-8")

    def _client(self, root: Path) -> ClientConfig:
        from cw.models import ClientConfig

        return ClientConfig(name="client-a", workspace_path=root)

    def test_absent_file_no_result(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        assert _check_review_strategy({"client-a": self._client(tmp_path)}) == []

    def test_ci_mode_no_result(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy:\n  mode: ci\n")
        assert _check_review_strategy({"client-a": self._client(tmp_path)}) == []

    def test_absent_key_no_result(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "tracking:\n  primary:\n    system: github-issues\n")
        assert _check_review_strategy({"client-a": self._client(tmp_path)}) == []

    def test_repo_owner_with_handle_no_result(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy:\n  mode: repo_owner\n  repo_owner: a\n")
        assert _check_review_strategy({"client-a": self._client(tmp_path)}) == []

    def test_unrecognized_mode_warns(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy:\n  mode: bogus\n")
        results = _check_review_strategy({"client-a": self._client(tmp_path)})
        assert len(results) == 1
        assert results[0].ok is True
        assert results[0].warn is True
        assert "bogus" in results[0].detail

    def test_repo_owner_missing_handle_warns(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy:\n  mode: repo_owner\n")
        results = _check_review_strategy({"client-a": self._client(tmp_path)})
        assert len(results) == 1
        assert results[0].warn is True
        assert "repo_owner" in results[0].detail

    def test_reviewer_team_missing_handle_warns(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy:\n  mode: reviewer_team\n")
        results = _check_review_strategy({"client-a": self._client(tmp_path)})
        assert len(results) == 1
        assert results[0].warn is True
        assert "reviewer_team" in results[0].detail

    def test_non_dict_block_warns(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy: not-a-dict\n")
        results = _check_review_strategy({"client-a": self._client(tmp_path)})
        assert len(results) == 1
        assert results[0].warn is True

    def test_malformed_yaml_no_result(self, tmp_path: Path) -> None:
        # A parse failure is already surfaced by the tracker check; this check
        # stays quiet rather than double-reporting.
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "review_strategy: [unclosed\n")
        assert _check_review_strategy({"client-a": self._client(tmp_path)}) == []

    def test_non_dict_root_no_result(self, tmp_path: Path) -> None:
        from cw.doctor import _check_review_strategy

        self._write(tmp_path, "just-a-string\n")
        assert _check_review_strategy({"client-a": self._client(tmp_path)}) == []

    def test_run_doctor_includes_review_strategy_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        monkeypatch.setattr("cw.doctor.config_checks._gh_on_path", lambda: True)
        self._write(tmp_path, "review_strategy:\n  mode: bogus\n")
        monkeypatch.setattr(
            "cw.doctor._deps.load_clients",
            lambda: {"client-a": self._client(tmp_path)},
        )
        report = run_doctor()
        names = [c.name for c in report.checks]
        assert any(n.startswith("review-strategy/") for n in names)


class TestWedgeDeadSessionBlockedOnUser:
    """Dead-session BLOCKED_ON_USER tasks are detected and reaped by doctor."""

    def _make_session(
        self,
        sid: str,
        surface_ref: str | None = "s:dead.1",
    ) -> Session:
        from cw.models import SessionOrigin

        return _make_daemon_session(
            id=sid,
            name=f"client-a/auto-dev/{sid}",
            client="client-a",
            origin=SessionOrigin.USER,
            workspace_path=Path("/tmp/ws"),
            surface_ref=surface_ref,
            worktree_path=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def _make_blocked_task(
        self,
        ticket_id: str,
        session_id: str | None = "dead-sess-1",
        created_at: datetime | None = None,
        pr_url: str | None = None,
        disposition: str | None = None,
        blocked_reason: str | None = None,
    ) -> TicketTask:
        from cw.models import QueueItemStatus

        if created_at is not None:
            return _make_ticket_task(
                ticket_id=ticket_id,
                client="client-a",
                status=QueueItemStatus.BLOCKED_ON_USER,
                session_id=session_id,
                created_at=created_at,
                pr_url=pr_url,
                disposition=disposition,
                blocked_reason=blocked_reason,
            )
        return _make_ticket_task(
            ticket_id=ticket_id,
            client="client-a",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id=session_id,
            pr_url=pr_url,
            disposition=disposition,
            blocked_reason=blocked_reason,
        )

    def test_blocked_on_user_dead_surface_detected_and_reverted(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """session_id set, surface_ref absent from live ids → detected + reverted."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        # surface_ref NOT added to live — it's dead
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("dead-sess-1", surface_ref="s:dead.1")
        save_state(CwState(sessions=[sess]))
        task = self._make_blocked_task("TST-590-A", session_id="dead-sess-1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-590-A")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        # finding should have been generated
        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/blocked-on-user-dead-session" in classes

    def test_blocked_on_user_none_session_id_detected_and_reverted(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """session_id is None → detected as dead and reverted to PENDING."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        task = self._make_blocked_task("TST-590-B", session_id=None)
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-590-B")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/blocked-on-user-dead-session" in classes

    def test_blocked_on_user_duplicate_ticket_collapse(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """3 tasks same ticket; oldest → PENDING, newer duplicates → CANCELLED."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        t1 = self._make_blocked_task(
            "TST-590-C",
            session_id=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        t2 = self._make_blocked_task(
            "TST-590-C",
            session_id=None,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        t3 = self._make_blocked_task(
            "TST-590-C",
            session_id=None,
            created_at=datetime(2026, 1, 3, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[t1, t2, t3]))

        run_doctor(reap=True)

        store = load_dev_queue()
        tasks = [t for t in store.tasks if t.ticket_id == "TST-590-C"]
        pending = [t for t in tasks if t.status == QueueItemStatus.PENDING]
        cancelled = [t for t in tasks if t.status == QueueItemStatus.CANCELLED]
        assert len(pending) == 1
        assert len(cancelled) == 2
        # The oldest (t1) becomes PENDING
        assert pending[0].created_at == datetime(2026, 1, 1, tzinfo=UTC)

    def test_human_gated_park_not_detected_or_reverted(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A human-gated park with a dead session is not a wedge finding (#1653).

        The worker behind every human-gated park has legitimately exited, so
        the dead-session heuristic matches all of them — but reverting one
        mechanically re-dispatches a ticket with zero new information and
        reproduces the identical park. Covers all four gate dispositions.
        """
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        gate_dispositions = [
            "ambiguities_pending_resolution",
            "premises_pending_verification",
            "plan_pending_approval",
            "review_pending_approval",
        ]
        for disposition in gate_dispositions:
            save_state(CwState(sessions=[]))
            task = self._make_blocked_task(
                "TST-1653-A", session_id=None, disposition=disposition
            )
            save_dev_queue(DevQueueStore(tasks=[task]))

            report = run_doctor(reap=True)

            store = load_dev_queue()
            t = next(t for t in store.tasks if t.ticket_id == "TST-1653-A")
            assert t.status == QueueItemStatus.BLOCKED_ON_USER, disposition
            assert t.disposition == disposition
            gated_findings = [
                f
                for f in report.wedge_findings
                if f.wedge_class == "wedge/blocked-on-user-dead-session"
                and f.ticket_id == "TST-1653-A"
            ]
            assert gated_findings == [], disposition

    def test_dirty_worktree_park_not_detected_or_reverted(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A dirty_worktree park is not a dead-session wedge (#2114).

        Its session_id is None by construction, so the heuristic would match
        it -- but a PENDING revert re-claims the same stale tree and re-derives
        the identical park; the remedy is the operator acting on the
        breadcrumb, never the reap path.
        """
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )
        save_state(CwState(sessions=[]))
        task = self._make_blocked_task(
            "TST-2114", session_id=None, disposition="dirty_worktree"
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "TST-2114")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == "dirty_worktree"
        assert [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/blocked-on-user-dead-session"
            and f.ticket_id == "TST-2114"
        ] == []

    @pytest.mark.parametrize(
        ("disposition", "blocked_reason"),
        [
            ("finalize_gate_held", None),
            ("stale_dispatch_gate", None),
            ("attempt_cap_blocked", None),
            ("blocked", "codex_fix_scope_drift"),
            ("blocked", "codex_fix_growth_budget_exceeded"),
        ],
    )
    def test_operator_gated_park_not_detected_or_reverted(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        disposition: str,
        blocked_reason: str | None,
    ) -> None:
        """An operator-gated park with a dead session is not a wedge (#2730).

        The reap's PENDING revert re-derives the same park or re-dispatches a
        ticket that already has a PR, so neither a finding nor a revert.
        """
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )
        save_state(CwState(sessions=[]))
        task = self._make_blocked_task(
            "TST-2730-A",
            session_id=None,
            disposition=disposition,
            blocked_reason=blocked_reason,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "TST-2730-A")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == disposition
        assert t.blocked_reason == blocked_reason
        assert [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/blocked-on-user-dead-session"
            and f.ticket_id == "TST-2730-A"
        ] == []

    @pytest.mark.parametrize(
        ("disposition", "blocked_reason"),
        [("blocked", "impl_failed"), (None, None)],
    )
    def test_non_gated_dead_session_park_still_detected(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        disposition: str | None,
        blocked_reason: str | None,
    ) -> None:
        """Positive control (#2730): no operator gate -> finding with --reap recipe."""
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.models import CwState, DevQueueStore
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )
        save_state(CwState(sessions=[]))
        task = self._make_blocked_task(
            "TST-2730-B",
            session_id=None,
            disposition=disposition,
            blocked_reason=blocked_reason,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor()

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/blocked-on-user-dead-session"
            and f.ticket_id == "TST-2730-B"
        ]
        assert len(findings) == 1
        assert "cw doctor --reap" in findings[0].recipe

    def test_collapse_leaves_operator_gated_row_untouched(
        self,
        tmp_config_dir: Path,
    ) -> None:
        """Collapse never reverts an operator-gated row, even the oldest (#2730)."""
        from cw.doctor.wedge import _collapse_blocked_on_user_tasks
        from cw.models import DevQueueStore, QueueItemStatus

        gated_oldest = self._make_blocked_task(
            "TST-2730-C",
            session_id=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            disposition="blocked",
            blocked_reason="codex_fix_scope_drift",
        )
        plain_younger = self._make_blocked_task(
            "TST-2730-C",
            session_id=None,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        queue = DevQueueStore(tasks=[gated_oldest, plain_younger])

        changed = _collapse_blocked_on_user_tasks(queue, {("client-a", "TST-2730-C")})

        assert changed is True
        assert gated_oldest.status == QueueItemStatus.BLOCKED_ON_USER
        assert plain_younger.status == QueueItemStatus.PENDING

    def test_collapse_all_operator_gated_is_noop(self, tmp_config_dir: Path) -> None:
        """A ticket whose only blocked row is operator-gated is not mutated."""
        from cw.doctor.wedge import _collapse_blocked_on_user_tasks
        from cw.models import DevQueueStore, QueueItemStatus

        task = self._make_blocked_task(
            "TST-2730-D", session_id=None, disposition="finalize_gate_held"
        )
        queue = DevQueueStore(tasks=[task])

        assert (
            _collapse_blocked_on_user_tasks(queue, {("client-a", "TST-2730-D")})
            is False
        )
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_collapse_leaves_human_gated_sibling_untouched(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Collapse reverts only non-gated rows; a human-gated sibling stays.

        The gated row is oldest — without the #1653 guard the collapse would
        pick it as the revert target verbatim.
        """
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        gated_oldest = self._make_blocked_task(
            "TST-1653-B",
            session_id=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            disposition="ambiguities_pending_resolution",
        )
        plain_younger = self._make_blocked_task(
            "TST-1653-B",
            session_id=None,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[gated_oldest, plain_younger]))

        run_doctor(reap=True)

        store = load_dev_queue()
        tasks = sorted(
            (t for t in store.tasks if t.ticket_id == "TST-1653-B"),
            key=lambda t: t.created_at,
        )
        assert tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert tasks[0].disposition == "ambiguities_pending_resolution"
        assert tasks[1].status == QueueItemStatus.PENDING

    def test_blocked_on_user_with_pr_url_not_reverted(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Dead-session task with pr_url set → stays BLOCKED_ON_USER (#912)."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        task = self._make_blocked_task(
            "TST-912-A",
            session_id=None,
            pr_url="https://github.com/o/r/pull/1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-912-A")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.pr_url == "https://github.com/o/r/pull/1"

    def test_blocked_on_user_oldest_has_pr_url_whole_ticket_skipped(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Oldest has pr_url, younger sibling none → both stay BLOCKED (#912)."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        oldest = self._make_blocked_task(
            "TST-912-B",
            session_id=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            pr_url="https://github.com/o/r/pull/2",
        )
        younger = self._make_blocked_task(
            "TST-912-B",
            session_id=None,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[oldest, younger]))

        run_doctor(reap=True)

        store = load_dev_queue()
        tasks = [t for t in store.tasks if t.ticket_id == "TST-912-B"]
        assert len(tasks) == 2
        assert all(t.status == QueueItemStatus.BLOCKED_ON_USER for t in tasks)

    def test_blocked_on_user_without_pr_url_still_collapses(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """pr_url=None → still reverts to PENDING (regression guard for #912)."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        task = self._make_blocked_task("TST-912-C", session_id=None, pr_url=None)
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-912-C")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None

    def test_blocked_on_user_live_session_not_reaped(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """surface_ref present in live ids → NOT reaped."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        live_ref = "s:live.1"
        daemon._live.add(live_ref)  # surface IS in the live roster
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("live-sess-d", surface_ref=live_ref)
        save_state(CwState(sessions=[sess]))
        task = self._make_blocked_task("TST-590-D", session_id="live-sess-d")
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-590-D")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_blocked_on_user_reap_session_by_selector_extends_to_blocked(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """_reap_session_by_selector reverts BLOCKED_ON_USER when no RUNNING task."""
        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CompletionReason,
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        # session name must encode ticket_id via client-a/auto-dev/<ticket_id>
        sess = Session(
            id="sel-sess-1",
            name="client-a/auto-dev/sel-ticket-1",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        save_state(CwState(sessions=[sess]))
        task = self._make_blocked_task("sel-ticket-1", session_id="sel-sess-1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = _reap_session_by_selector("sel-sess-1")

        assert result is True
        state = load_state()
        updated = next(s for s in state.sessions if s.id == "sel-sess-1")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.USER

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "sel-ticket-1")
        assert t.status == QueueItemStatus.PENDING

    def test_blocked_on_user_duplicate_via_reap_session_collapse(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """_reap_session_by_selector collapses duplicate BLOCKED_ON_USER tasks."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_session_by_selector
        from cw.models import (
            CwState,
            DevQueueStore,
            QueueItemStatus,
            Session,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )

        # session name encodes ticket_id "dup-ticket-1"
        sess = Session(
            id="dup-sess-1",
            name="client-a/auto-dev/dup-ticket-1",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        save_state(CwState(sessions=[sess]))
        t1 = self._make_blocked_task(
            "dup-ticket-1",
            session_id="dup-sess-1",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        t2 = self._make_blocked_task(
            "dup-ticket-1",
            session_id=None,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[t1, t2]))

        result = _reap_session_by_selector("dup-sess-1")

        assert result is True
        store = load_dev_queue()
        tasks = [t for t in store.tasks if t.ticket_id == "dup-ticket-1"]
        pending = [t for t in tasks if t.status == QueueItemStatus.PENDING]
        cancelled = [t for t in tasks if t.status == QueueItemStatus.CANCELLED]
        assert len(pending) == 1
        assert len(cancelled) == 1
        assert pending[0].created_at == datetime(2026, 1, 1, tzinfo=UTC)

    def test_blocked_on_user_dead_session_via_run_doctor_reap(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Integration: state + queue + daemon → run_doctor(reap=True) → PENDING."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        # surface NOT in live
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )
        _stub_claude_version_ok(monkeypatch)

        sess = self._make_session("integ-sess", surface_ref="s:gone.1")
        save_state(CwState(sessions=[sess]))
        task = self._make_blocked_task("integ-ticket", session_id="integ-sess")
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "integ-ticket")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/blocked-on-user-dead-session" in classes

    def test_blocked_on_user_no_surface_ref_treated_as_dead(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """session_id set but session.surface_ref=None → treated as dead."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("no-ref-sess", surface_ref=None)
        save_state(CwState(sessions=[sess]))
        task = self._make_blocked_task("TST-590-H", session_id="no-ref-sess")
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-590-H")
        assert t.status == QueueItemStatus.PENDING

    def test_terminal_sibling_park_not_detected_by_class_5(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A terminal_sibling park is not a class-5 finding (#2100).

        Mirrors test_human_gated_park_not_detected_or_reverted: the row always
        looks "dead" to the class-5 heuristic (session_id is None), but its
        remedy is CANCEL via the dedicated class-7 detector, never a PENDING
        revert -- reverting it would just get it re-parked terminal_sibling on
        the next reconcile pass.
        """
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.blocked_on_user.get_native_daemon_client", lambda: daemon
        )

        save_state(CwState(sessions=[]))
        task = self._make_blocked_task(
            "TST-2100-A", session_id=None, disposition="terminal_sibling"
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-2100-A")
        # Untouched by class-5 (would revert to PENDING); class-7 cancels it
        # instead (see TestWedgeTerminalSiblingPark).
        assert t.status == QueueItemStatus.CANCELLED
        class5_findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/blocked-on-user-dead-session"
            and f.ticket_id == "TST-2100-A"
        ]
        assert class5_findings == []

    def test_collapse_leaves_terminal_sibling_sibling_untouched(
        self, tmp_config_dir: Path
    ) -> None:
        """_collapse_blocked_on_user_tasks skips a terminal_sibling row and
        collapses only the genuine sibling (#2100).

        The terminal_sibling row is oldest -- without the #2100 guard the
        collapse would pick it as the revert-to-PENDING target verbatim.
        Exercises ``_collapse_blocked_on_user_tasks`` directly (mirroring
        ``TestWedgeReapRecipes``'s isolation style) rather than through
        ``run_doctor``: a full doctor run's post-reap ``reconcile()`` pass
        would immediately re-park the reverted PENDING row terminal_sibling
        again via ``park_terminal_sibling_tasks`` -- correct, pre-existing
        dev-queue behavior (any PENDING row of a ticket with a terminal
        sibling is re-parked, #876), but orthogonal to what this test checks.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor.wedge import _collapse_blocked_on_user_tasks
        from cw.models import DevQueueStore, QueueItemStatus

        sibling_oldest = self._make_blocked_task(
            "TST-2100-B",
            session_id=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            disposition="terminal_sibling",
        )
        dead_younger = self._make_blocked_task(
            "TST-2100-B",
            session_id=None,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[sibling_oldest, dead_younger]))

        store = load_dev_queue()
        changed = _collapse_blocked_on_user_tasks(store, {("client-a", "TST-2100-B")})
        assert changed is True
        save_dev_queue(store)

        after = load_dev_queue()
        tasks = sorted(
            (t for t in after.tasks if t.ticket_id == "TST-2100-B"),
            key=lambda t: t.created_at,
        )
        # The terminal_sibling row is untouched -- still BLOCKED_ON_USER.
        assert tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert tasks[0].disposition == "terminal_sibling"
        # The genuine dead-session row IS collapsed to PENDING.
        assert tasks[1].status == QueueItemStatus.PENDING


# ---------------------------------------------------------------------------
# TestWedgeTerminalSiblingPark (GitHub #2100)
# ---------------------------------------------------------------------------


class TestWedgeTerminalSiblingPark:
    """The dedicated class-7 wedge: BLOCKED_ON_USER terminal_sibling parks."""

    def _make_sibling_task(
        self,
        ticket_id: str,
        *,
        attempts: int = 0,
        session_id: str | None = None,
        disposition: str | None = "terminal_sibling",
    ) -> TicketTask:
        from cw.models import QueueItemStatus

        return _make_ticket_task(
            ticket_id=ticket_id,
            client="client-a",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id=session_id,
            disposition=disposition,
            attempts=attempts,
        )

    def test_detects_and_reports_recipe(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        task = self._make_sibling_task("TST-2100-C")
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=False)

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/terminal-sibling-park"
            and f.ticket_id == "TST-2100-C"
        ]
        assert len(findings) == 1
        assert "cancel" in findings[0].recipe.lower()

    def test_detection_only_does_not_mutate_without_reap(
        self, tmp_config_dir: Path
    ) -> None:
        """ADR-0006 signal-only: detection alone never mutates the row."""
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        task = self._make_sibling_task("TST-2100-D")
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=False)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-2100-D")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == "terminal_sibling"

    def test_reap_cancels_the_row(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        task = self._make_sibling_task("TST-2100-E")
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-2100-E")
        assert t.status == QueueItemStatus.CANCELLED

    def test_reap_never_touches_the_real_completed_row(
        self, tmp_config_dir: Path
    ) -> None:
        """The ticket's real (non-duplicate) row is left completely alone."""
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        sibling = self._make_sibling_task("TST-2100-F")
        real = _make_ticket_task(
            ticket_id="TST-2100-F",
            client="client-a",
            status=QueueItemStatus.COMPLETED,
            pr_url="https://github.com/o/r/pull/1",
        )
        save_dev_queue(DevQueueStore(tasks=[sibling, real]))

        run_doctor(reap=True)

        store = load_dev_queue()
        tasks = {t.status: t for t in store.tasks if t.ticket_id == "TST-2100-F"}
        assert tasks[QueueItemStatus.CANCELLED].disposition is None
        assert (
            tasks[QueueItemStatus.COMPLETED].pr_url == "https://github.com/o/r/pull/1"
        )

    def test_attempts_nonzero_not_detected(self, tmp_config_dir: Path) -> None:
        """Claim history (attempts > 0) is not the narrow duplicate shape.

        Deliberately conservative (#2100): only a row that was NEVER claimed
        is safe to auto-cancel under --reap. A row with claim history is left
        for an operator to inspect via `cw dev-queue remove --status
        blocked_on_user --disposition terminal_sibling`.
        """
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import DevQueueStore, QueueItemStatus

        task = self._make_sibling_task("TST-2100-G", attempts=1)
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/terminal-sibling-park"
        ]
        assert findings == []
        # Also excluded from class-5 (disposition-based, regardless of
        # attempts) -- untouched, not reverted to PENDING.
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TST-2100-G")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_session_id_set_not_detected(self, tmp_config_dir: Path) -> None:
        """A non-None session_id is not the narrow duplicate shape either."""
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        task = self._make_sibling_task("TST-2100-H", session_id="sess-1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=False)

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/terminal-sibling-park"
        ]
        assert findings == []

    def test_other_disposition_not_detected(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        task = self._make_sibling_task("TST-2100-I", disposition="awaiting_operator")
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=False)

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/terminal-sibling-park"
        ]
        assert findings == []


# TestCheckLoopLiveness
# ---------------------------------------------------------------------------


class TestCheckLoopLiveness:
    """Tests for _check_loop_liveness."""

    def test_stale_tick_with_pending_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Stale tick_at + pending>0 → warn=True."""
        from datetime import timedelta

        from cw.doctor import _check_loop_liveness

        stale_at = datetime.now(UTC) - timedelta(seconds=200)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            lambda: {"test-client": _make_tick_summary(pending=2, tick_at=stale_at)},
        )
        results = _check_loop_liveness()
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert "loop-liveness" in warn_results[0].name
        assert "test-client" in warn_results[0].name

    def test_fresh_tick_does_not_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Fresh tick_at → no warn."""
        from datetime import timedelta

        from cw.doctor import _check_loop_liveness

        fresh_at = datetime.now(UTC) - timedelta(seconds=10)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            lambda: {"test-client": _make_tick_summary(pending=2, tick_at=fresh_at)},
        )
        results = _check_loop_liveness()
        assert not any(r.warn for r in results)

    def test_empty_tick_data_returns_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Empty tick_data (no-tick-ever) → ok, no warn."""
        from cw.doctor import _check_loop_liveness

        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            dict,
        )
        results = _check_loop_liveness()
        assert len(results) == 1
        assert results[0].ok is True
        assert results[0].warn is False

    def test_stale_tick_without_pending_does_not_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Stale tick but pending=0 → no warn."""
        from datetime import timedelta

        from cw.doctor import _check_loop_liveness

        stale_at = datetime.now(UTC) - timedelta(seconds=200)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            lambda: {"test-client": _make_tick_summary(pending=0, tick_at=stale_at)},
        )
        results = _check_loop_liveness()
        assert not any(r.warn for r in results)

    @staticmethod
    def _save_marker(client_name: str, ticket_id: str = "1723") -> None:
        from cw.dispatch_state import (
            ExecutorBlockedMarker,
            save_executor_blocked_marker,
        )

        save_executor_blocked_marker(
            ExecutorBlockedMarker(
                client=client_name,
                ticket_id=ticket_id,
                executor="codex",
                reviewer_role=None,
                started_at=datetime.now(UTC),
                session_id=f"sid-{ticket_id}",
            )
        )

    def test_stale_tick_with_pending_and_live_marker_does_not_warn(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """A live executor-blocked marker suppresses the liveness warn (#1742)."""
        from datetime import timedelta

        from cw.doctor import _check_loop_liveness

        stale_at = datetime.now(UTC) - timedelta(seconds=200)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            lambda: {"test-client": _make_tick_summary(pending=2, tick_at=stale_at)},
        )
        self._save_marker("test-client")
        results = _check_loop_liveness()
        assert not any(r.warn for r in results)

    def test_stale_tick_with_pending_and_marker_for_other_client_still_warns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """Suppression is client-scoped, not fleet-global (#1742)."""
        from datetime import timedelta

        from cw.doctor import _check_loop_liveness

        stale_at = datetime.now(UTC) - timedelta(seconds=200)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            lambda: {"test-client": _make_tick_summary(pending=2, tick_at=stale_at)},
        )
        self._save_marker("other-client")
        results = _check_loop_liveness()
        warn_results = [r for r in results if r.warn]
        assert len(warn_results) == 1
        assert "test-client" in warn_results[0].name

    def test_check_loop_liveness_delegates_to_shared_predicate(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        """The on-demand check reuses ``_stale_pending_clients`` (#1875).

        The dispatch loop's proactive watchdog computes the identical
        stale+pending+not-executor-blocked predicate. A spy here is the guard
        against the two re-diverging into copy-pasted loop bodies: if this
        check stops delegating, the marker-suppression rule can drift on one
        side only and the watchdog starts spamming false positives.
        """
        from datetime import timedelta

        from cw.dispatch import TICK_STALE_SECONDS, _stale_pending_clients
        from cw.doctor import _check_loop_liveness

        stale_at = datetime.now(UTC) - timedelta(seconds=200)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            lambda: {"test-client": _make_tick_summary(pending=2, tick_at=stale_at)},
        )
        calls: list[dict[str, Any]] = []
        real = _stale_pending_clients

        def _spy(tick_data: Any, **kwargs: Any) -> Any:
            calls.append({"tick_data": tick_data, **kwargs})
            return real(tick_data, **kwargs)

        monkeypatch.setattr("cw.doctor.loop_health._stale_pending_clients", _spy)
        results = _check_loop_liveness()

        assert len(calls) == 1
        assert calls[0]["stale_after_seconds"] == TICK_STALE_SECONDS
        assert calls[0]["blocked_clients"] == set()
        assert [r.warn for r in results] == [True]

    def test_run_doctor_includes_liveness_check(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_config_dir: Path,
    ) -> None:
        """run_doctor() includes at least one loop-liveness CheckResult."""
        _stub_claude_version_ok(monkeypatch)
        monkeypatch.setattr(
            "cw.doctor.loop_health.latest_tick_summary_by_client",
            dict,
        )
        report = run_doctor()
        liveness_checks = [c for c in report.checks if "loop-liveness" in c.name]
        assert liveness_checks, "expected at least one loop-liveness check in report"


# ---------------------------------------------------------------------------
# TestCheckDispatchRepoHead
# ---------------------------------------------------------------------------


class TestCheckDispatchRepoHead:
    """Tests for _check_dispatch_repo_head doctor check."""

    def _write_client(
        self, tmp_config_dir: Path, tmp_path: Path, name: str = "my-client"
    ) -> Path:
        workspace = tmp_path / name
        workspace.mkdir()
        write_clients_yaml(ClientSpec(name, workspace, default_branch="main"))
        return workspace

    def test_on_default_branch_returns_empty(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """HEAD on default_branch → no check results emitted."""
        from cw.doctor import _check_dispatch_repo_head

        self._write_client(tmp_config_dir, tmp_path)
        monkeypatch.setattr("cw.doctor.linkage.get_head_branch", lambda _: "main")

        results = _check_dispatch_repo_head({"my-client": _load_client("my-client")})

        assert results == []

    def test_off_default_branch_returns_warn(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """HEAD on wrong branch → warn CheckResult with remediation hint."""
        from cw.doctor import _check_dispatch_repo_head

        workspace = self._write_client(tmp_config_dir, tmp_path)
        monkeypatch.setattr("cw.doctor.linkage.get_head_branch", lambda _: "feature-x")

        results = _check_dispatch_repo_head({"my-client": _load_client("my-client")})

        assert len(results) == 1
        r = results[0]
        assert r.name == "dispatch-repo-head/my-client"
        assert r.ok is True
        assert r.warn is True
        assert "feature-x" in r.detail
        assert "main" in r.detail
        assert str(workspace) in r.detail
        assert "checkout" in r.detail

    def test_detached_head_returns_warn(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """HEAD detached (get_head_branch returns None) → warn with 'detached'."""
        from cw.doctor import _check_dispatch_repo_head

        workspace = self._write_client(tmp_config_dir, tmp_path)
        monkeypatch.setattr("cw.doctor.linkage.get_head_branch", lambda _: None)

        results = _check_dispatch_repo_head({"my-client": _load_client("my-client")})

        assert len(results) == 1
        r = results[0]
        assert r.name == "dispatch-repo-head/my-client"
        assert r.ok is True
        assert r.warn is True
        assert "detached" in r.detail
        assert "main" in r.detail
        assert str(workspace) in r.detail
        assert "checkout" in r.detail

    def test_oserror_returns_warn_no_crash(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """OSError from get_head_branch → graceful-degrade warn, no crash."""
        from cw.doctor import _check_dispatch_repo_head

        self._write_client(tmp_config_dir, tmp_path)

        def _raise(client: object) -> str:
            msg = "git: not found"
            raise OSError(msg)

        monkeypatch.setattr("cw.doctor.linkage.get_head_branch", _raise)

        results = _check_dispatch_repo_head({"my-client": _load_client("my-client")})

        assert len(results) == 1
        r = results[0]
        assert r.name == "dispatch-repo-head/my-client"
        assert r.ok is True
        assert r.warn is True
        assert "could not read HEAD" in r.detail
        assert "git: not found" in r.detail

    def test_no_clients_returns_empty(self) -> None:
        """Empty client dict → []."""
        from cw.doctor import _check_dispatch_repo_head

        assert _check_dispatch_repo_head({}) == []

    def test_run_doctor_wires_check(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_doctor surfaces dispatch-repo-head warn when HEAD is off default."""
        _stub_claude_version_ok(monkeypatch)
        self._write_client(tmp_config_dir, tmp_path)
        monkeypatch.setattr("cw.doctor.linkage.get_head_branch", lambda _: "hotfix")

        report = run_doctor()

        head_checks = [
            c for c in report.checks if c.name.startswith("dispatch-repo-head/")
        ]
        assert len(head_checks) == 1
        assert head_checks[0].warn is True
        assert "hotfix" in head_checks[0].detail


class TestCheckCrossRepoRows:
    """Tests for _check_cross_repo_rows advisory doctor check (GitHub #1198)."""

    def _write_client_repo(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        remote_url: str | None,
        name: str = "acme",
    ) -> Path:
        """clients.yaml with *name*'s workspace at a git repo whose origin is
        *remote_url* (or no remote when None). Returns the workspace path."""
        workspace = tmp_path / name
        workspace.mkdir()
        _git_sandbox.run("init", cwd=str(workspace), text=False)
        if remote_url is not None:
            _git_sandbox.run(
                "remote", "add", "origin", remote_url, cwd=str(workspace), text=False
            )
        write_clients_yaml(ClientSpec(name, workspace, default_branch="main"))
        return workspace

    def _save_row(self, pr_url: str | None, client: str = "acme") -> str:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, TicketTask

        task = TicketTask(ticket_id="GEN-1", client=client, pr_url=pr_url)
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task.ticket_id

    def test_mismatch_returns_warn(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        from cw.doctor import _check_cross_repo_rows

        self._write_client_repo(
            tmp_config_dir, tmp_path, "https://github.com/acme/other-repo.git"
        )
        ticket_id = self._save_row("https://github.com/acme/widgets/pull/42")

        results = _check_cross_repo_rows({"acme": _load_client("acme")})

        assert len(results) == 1
        r = results[0]
        assert r.name == f"cross-repo/{ticket_id}"
        assert r.ok is True
        assert r.warn is True
        assert "acme/widgets" in r.detail
        assert "acme/other-repo" in r.detail

    def test_match_returns_empty(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        from cw.doctor import _check_cross_repo_rows

        self._write_client_repo(
            tmp_config_dir, tmp_path, "https://github.com/acme/widgets.git"
        )
        self._save_row("https://github.com/acme/widgets/pull/42")

        assert _check_cross_repo_rows({"acme": _load_client("acme")}) == []

    def test_unresolvable_remote_returns_empty(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        # No origin remote -> unresolvable -> fail-open (no warn).
        from cw.doctor import _check_cross_repo_rows

        self._write_client_repo(tmp_config_dir, tmp_path, None)
        self._save_row("https://github.com/acme/widgets/pull/42")

        assert _check_cross_repo_rows({"acme": _load_client("acme")}) == []

    def test_no_pr_url_returns_empty(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_cross_repo_rows

        self._write_client_repo(
            tmp_config_dir, tmp_path, "https://github.com/acme/other-repo.git"
        )
        self._save_row(None)

        assert _check_cross_repo_rows({"acme": _load_client("acme")}) == []

    def test_unknown_client_returns_empty(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.doctor import _check_cross_repo_rows

        self._write_client_repo(
            tmp_config_dir, tmp_path, "https://github.com/acme/other-repo.git"
        )
        # Row's client is not in the passed clients dict -> skipped.
        self._save_row("https://github.com/acme/widgets/pull/42", client="ghost")

        assert _check_cross_repo_rows({"acme": _load_client("acme")}) == []

    def test_unparseable_pr_url_returns_empty(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        # pr_url set but not a parseable GitHub PR url -> skipped (fail-open).
        from cw.doctor import _check_cross_repo_rows

        self._write_client_repo(
            tmp_config_dir, tmp_path, "https://github.com/acme/other-repo.git"
        )
        self._save_row("https://example.com/not-a-pr")

        assert _check_cross_repo_rows({"acme": _load_client("acme")}) == []

    def test_queue_load_failure_returns_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A broken queue is already reported by _check_dev_queue; this check
        # degrades to [] rather than double-reporting.
        from cw.doctor import _check_cross_repo_rows

        def _boom() -> None:
            msg = "queue unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.doctor._deps.load_dev_queue", _boom)
        assert _check_cross_repo_rows({}) == []

    def test_run_doctor_wires_check(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_doctor surfaces the cross-repo warn without flipping report.ok."""
        _stub_claude_version_ok(monkeypatch)
        self._write_client_repo(
            tmp_config_dir, tmp_path, "https://github.com/acme/other-repo.git"
        )
        self._save_row("https://github.com/acme/widgets/pull/42")

        report = run_doctor()

        cross_checks = [c for c in report.checks if c.name.startswith("cross-repo/")]
        assert len(cross_checks) == 1
        assert cross_checks[0].warn is True
        assert cross_checks[0].ok is True
        # Advisory-only: a warn never flips report.ok (only c.ok ANDs in).
        assert all(c.ok for c in cross_checks)


def _load_client(name: str) -> ClientConfig:
    """Load a single ClientConfig by name from the current config."""
    from cw.config import load_clients

    return load_clients()[name]


# ---------------------------------------------------------------------------
# _check_wedge_active_no_daemon_entry  (#925)
# ---------------------------------------------------------------------------


class TestWedgeActiveNoDaemonEntry:
    """wedge/active-no-daemon-entry: ACTIVE session absent from daemon live roster."""

    def _make_session(
        self,
        sid: str = "phantom-sess-1",
        *,
        surface_ref: str = "s:phantom.1",
        status_active: bool = True,
        old: bool = True,
        purpose_orchestrate: bool = False,
    ) -> Session:
        from cw.models import (
            SessionPurpose,
            SessionStatus,
        )

        started = (
            datetime(2026, 1, 1, tzinfo=UTC)
            if old
            else datetime(2099, 1, 1, tzinfo=UTC)  # far future → within grace window
        )
        status = SessionStatus.ACTIVE if status_active else SessionStatus.IDLE
        purpose = (
            SessionPurpose.ORCHESTRATE if purpose_orchestrate else SessionPurpose.IMPL
        )
        return _make_daemon_session(
            id=sid,
            name=f"client-a/auto-dev/{sid}",
            client="client-a",
            purpose=purpose,
            status=status,
            workspace_path=Path("/tmp/ws"),
            surface_ref=surface_ref,
            worktree_path=None,
            started_at=started,
        )

    def _write_roster(self, tmp_path: Path, *, supervisor_pid: int = 12345) -> None:
        """Write a roster.json with the given supervisorPid."""
        roster_path = tmp_path / "roster.json"
        roster_path.write_text(
            json.dumps({"supervisorPid": supervisor_pid, "workers": {}}),
            encoding="utf-8",
        )

    def test_active_no_daemon_entry_detected_and_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ACTIVE session not in live roster → finding present, session COMPLETED."""
        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        # surface_ref NOT in live — phantom
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("phantom-act-1", surface_ref="s:act.1")
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="phantom-act-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="phantom-act-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "phantom-act-1")
        from cw.models import SessionStatus

        assert updated.status == SessionStatus.COMPLETED

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "phantom-act-1")
        assert t.status == QueueItemStatus.PENDING

    def test_idle_status_also_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """IDLE session (not just ACTIVE) absent from roster → finding + reaped."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session(
            "idle-sess-1", surface_ref="s:idle.1", status_active=False
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "idle-sess-1")
        assert updated.status == SessionStatus.COMPLETED

    def test_within_spawn_grace_not_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Session started_at in future (within grace) → no finding, stays ACTIVE."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("grace-sess-1", surface_ref="s:grace.1", old=False)
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "grace-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_live_surface_not_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """surface_ref present in live roster → no finding."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        daemon._live.add("s:live.1")
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("live-sess-1", surface_ref="s:live.1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "live-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_orchestrate_purpose_excluded(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ORCHESTRATE sessions are excluded by compute_drift → no finding."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session(
            "orch-sess-1", surface_ref="s:orch.1", purpose_orchestrate=True
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "orch-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_no_surface_ref_not_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """surface_ref=None → compute_drift skips it → no finding."""
        from cw.config import load_state, save_state
        from cw.models import (
            CwState,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )

        sess = Session(
            id="no-ref-sess",
            name="client-a/auto-dev/no-ref-sess",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref=None,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "no-ref-sess")
        assert updated.status == SessionStatus.ACTIVE

    def test_reap_reverts_running_task_to_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """RUNNING TicketTask for the phantom session is reverted to PENDING."""
        from cw.config import save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus, TicketTask
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("run-task-sess", surface_ref="s:run.1")
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="run-task-sess",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="run-task-sess",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "run-task-sess")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None

    def test_detection_without_reap_does_not_mutate(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """reap=False → finding present but session stays ACTIVE."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("no-reap-sess", surface_ref="s:noreap.1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=False)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "no-reap-sess")
        assert updated.status == SessionStatus.ACTIVE

    def test_phantom_with_no_ticket_still_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-auto-dev name (no ticket_id) → still reaped, no queue mutation."""
        from cw.config import load_state, save_state
        from cw.models import (
            CwState,
            Session,
            SessionOrigin,
            SessionPurpose,
            SessionStatus,
        )
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", lambda: daemon
        )

        sess = Session(
            id="no-ticket-sess",
            # no auto-dev prefix → ticket_id_for_session returns None
            name="client-a/impl",
            client="client-a",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            origin=SessionOrigin.DAEMON,
            workspace_path=Path("/tmp/ws"),
            surface_ref="s:noticket.1",
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "no-ticket-sess")
        assert updated.status == SessionStatus.COMPLETED

    def test_daemon_not_alive_skips_reap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """supervisorPid absent from roster → outage guard fires, no findings."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        # Write roster with NO supervisorPid — daemon appears down
        roster_path.write_text(json.dumps({"workers": {}}), encoding="utf-8")
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )

        sess = self._make_session("outage-sess", surface_ref="s:outage.1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-no-daemon-entry" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "outage-sess")
        assert updated.status == SessionStatus.ACTIVE

    def test_reap_releases_hook_context_lock(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End-to-end: after reap, _write_hook_context does not raise."""
        import pytest

        from cw.config import save_state
        from cw.exceptions import HookContextConflictError
        from cw.models import CwState, SessionOrigin
        from cw.native_daemon import FakeNativeDaemonClient
        from cw.spawn import _write_hook_context

        roster_path = tmp_path / "roster.json"
        self._write_roster(tmp_path)
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", lambda: daemon
        )

        # Write a cw-context.json referencing the phantom session
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        claude_dir = worktree / ".claude"
        claude_dir.mkdir()
        context_path = claude_dir / "cw-context.json"
        context_path.write_text(
            json.dumps({"session_id": "lock-sess-1"}), encoding="utf-8"
        )

        sess = self._make_session("lock-sess-1", surface_ref="s:lock.1")
        save_state(CwState(sessions=[sess]))

        # Before reap: _write_hook_context raises because session is ACTIVE
        with pytest.raises(HookContextConflictError):
            _write_hook_context(
                worktree,
                session_id="new-sess",
                session_name="client-a/auto-dev/new-sess",
                client="client-a",
                purpose="impl",
                ticket_id="new-sess",
                origin=SessionOrigin.DAEMON,
            )

        # Reap the phantom
        run_doctor(reap=True)

        # After reap: _write_hook_context should succeed (session is now COMPLETED)
        _write_hook_context(
            worktree,
            session_id="new-sess-2",
            session_name="client-a/auto-dev/new-sess-2",
            client="client-a",
            purpose="impl",
            ticket_id="new-sess-2",
            origin=SessionOrigin.DAEMON,
        )


# ---------------------------------------------------------------------------
# TestWedgeActiveDaemonStaleNoSentinel (#2078)
# ---------------------------------------------------------------------------


class TestWedgeActiveDaemonStaleNoSentinel:
    """wedge/active-daemon-stale-no-sentinel: ACTIVE DAEMON session still

    present ("idle") in the daemon roster with a stale transcript and no
    terminal sentinel -- the roster-PRESENT mirror of
    wedge/active-no-daemon-entry, closing the permanent-defer race described
    in #2078.
    """

    _SURFACE_REF = "fake-short-id"

    def _write_roster(self, tmp_path: Path, *, supervisor_pid: int = 12345) -> Path:
        return _write_fake_roster(tmp_path, supervisor_pid=supervisor_pid)

    def _make_session(
        self,
        tmp_path: Path,
        worktree: Path,
        *,
        sid: str = "stuck-sess-1",
        purpose: SessionPurpose | None = None,
        last_result: dict[str, Any] | None = None,
    ) -> Session:
        from cw.models import SessionPurpose, SessionStatus

        return _make_daemon_session(
            id=sid,
            name=f"client-a/auto-dev/{sid}",
            client="client-a",
            purpose=purpose or SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=tmp_path / "ws",
            worktree_path=worktree,
            surface_ref=self._SURFACE_REF,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            last_result=last_result,
        )

    def _write_spawn_stamp(
        self, worktree: Path, *, unresolved_count: int, stamped_at: datetime
    ) -> None:
        _write_agent_spawn_stamp(
            worktree, unresolved_count=unresolved_count, stamped_at=stamped_at
        )

    def _setup_common(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[Path, FakeNativeDaemonClient]:
        return _install_fake_daemon_roster(
            tmp_path, monkeypatch, surface_ref=self._SURFACE_REF
        )

    def _stamp_transcript(
        self, home: Path, worktree: Path, *, stale_minutes: float
    ) -> Path:
        return _stamp_transcript_age(home, worktree, stale_minutes=stale_minutes)

    def test_stuck_session_detected_and_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """ACTIVE, roster-present, stale transcript, no sentinel -> finding + COMPLETED.

        Reproduces the #2078 residual state: the stop_hook.py background_tasks
        defer never resolves, so the session stays ACTIVE forever with its
        surface_ref still in the live roster (unlike class-6's
        roster-absent shape). Regression guard for the fix.
        """

        from cw.config import load_state, save_state
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.models import (
            CompletionReason,
            CwState,
            DevQueueStore,
            QueueItemStatus,
            SessionStatus,
            TicketTask,
        )

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(tmp_path, worktree)
        save_state(CwState(sessions=[sess]))
        task = TicketTask(
            ticket_id="stuck-sess-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="stuck-sess-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "stuck-sess-1")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.USER

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "stuck-sess-1")
        assert t.status == QueueItemStatus.PENDING

    def test_terminal_sentinel_present_not_flagged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A real terminal sentinel (#1692 boundary) suppresses the finding.

        Also pins the #2524 R2 boundary: a bare terminal-shaped result with no
        ``sentinel_partial_route_consumed`` marker is NOT the stranded
        routed-result class either, so ``--reap`` closes it under neither
        class and the session stays ACTIVE.
        """
        from cw.config import load_state, save_state
        from cw.doctor.routed_result_wedge import WEDGE_ROUTED_RESULT_STRANDED
        from cw.models import CwState, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(
            tmp_path,
            worktree,
            sid="sentinel-sess-1",
            last_result={"status": "shipped"},
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" not in classes
        assert WEDGE_ROUTED_RESULT_STRANDED not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "sentinel-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_outstanding_subagent_within_deadline_not_flagged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A subagent spawn still within its await deadline suppresses the finding."""
        from datetime import timedelta

        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)
        # Default fix_loop_await_deadline_minutes is 30; 5m old is well inside it.
        self._write_spawn_stamp(
            worktree,
            unresolved_count=1,
            stamped_at=datetime.now(UTC) - timedelta(minutes=5),
        )

        sess = self._make_session(tmp_path, worktree, sid="spawn-sess-1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "spawn-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_fresh_transcript_not_flagged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A recently-active transcript (still working) is never flagged."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=2)

        sess = self._make_session(tmp_path, worktree, sid="fresh-sess-1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "fresh-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_orchestrate_purpose_excluded(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A long-lived ORCHESTRATE session is never mistaken for a stuck spawn."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionPurpose, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(
            tmp_path,
            worktree,
            sid="orch-sess-1",
            purpose=SessionPurpose.ORCHESTRATE,
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "orch-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    @pytest.mark.parametrize("purpose_value", ["review", "plan", "finalize"])
    def test_non_orchestrate_purposes_are_flagged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        purpose_value: str,
    ) -> None:
        """#3253: only ORCHESTRATE is skipped; codex stage purposes are flagged."""
        from cw.config import save_state
        from cw.models import CwState, SessionPurpose

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(
            tmp_path,
            worktree,
            sid=f"{purpose_value}-sess-1",
            purpose=SessionPurpose(purpose_value),
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=False)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" in classes

    def test_signal_only_without_reap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """cw doctor (no --reap) surfaces the finding but leaves session ACTIVE."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(tmp_path, worktree, sid="signal-only-sess-1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=False)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "signal-only-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_json_output_includes_wedge_class(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json rendering carries the new wedge_class string."""
        from cw.config import save_state
        from cw.doctor import format_report_json
        from cw.models import CwState

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(tmp_path, worktree, sid="json-sess-1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=False)
        rendered = json.loads(format_report_json(report))

        wedge_classes = [f["wedge_class"] for f in rendered["wedge_findings"]]
        assert "wedge/active-daemon-stale-no-sentinel" in wedge_classes

    # #2153: the class-8 recipe reuses the liveness page's evidence suffix. The
    # base sentence loses its trailing period so the join reads "worker; ...".
    _RECIPE_BASE = (
        "ACTIVE session is idle in the daemon roster with a stale transcript "
        "and no terminal sentinel — likely finished but never signaled "
        "completion. Run: cw doctor --reap to mark COMPLETED and release the "
        "worker"
    )
    _RECIPE_REMEDY = (
        "; if you have confirmed the session is dead, run: cw spawn close "
        "--confirmed-dead stuck-sess-1 then: cw dev-queue requeue stuck-sess-1 "
        "-c client-a --from-cancelled"
    )
    _RECIPE_LEAD = "; evidence suggests this session is dead (confirm before closing)"

    def _write_api_error_transcript(self, home: Path, worktree: Path) -> datetime:
        """Timestamped 50m-flat (real clock) API Error transcript; returns cost ts."""
        from datetime import timedelta

        error_ts = datetime.now(UTC) - timedelta(minutes=50)
        cost_ts = error_ts + timedelta(minutes=1)
        _write_transcript_records(
            home, worktree, _api_error_then_cost_state_records(error_ts, cost_ts)
        )
        return cost_ts

    def _class8_findings(self, report: DoctorReport) -> list[WedgeFinding]:
        return [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/active-daemon-stale-no-sentinel"
        ]

    def test_recipe_carries_page_evidence_and_commands(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No --reap: the recipe names the last record and both commands."""
        from cw.config import load_state, save_state
        from cw.models import CwState, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        cost_ts = self._write_api_error_transcript(home, worktree)
        save_state(CwState(sessions=[self._make_session(tmp_path, worktree)]))

        report = run_doctor(reap=False)

        assert [f.wedge_class for f in report.wedge_findings] == [
            "wedge/active-daemon-stale-no-sentinel"
        ]
        (finding,) = self._class8_findings(report)
        assert finding.recipe == (
            f"{self._RECIPE_BASE}{self._RECIPE_LEAD}; last record cost-state at "
            f"{cost_ts.isoformat()} (API error: {_API_ERROR_TEXT}); flat 0.8h"
            f"{self._RECIPE_REMEDY}"
        )
        updated = next(s for s in load_state().sessions if s.id == "stuck-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_json_recipe_carries_page_evidence(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """format_report_json carries the extended recipe verbatim."""
        from cw.config import save_state
        from cw.doctor import format_report_json
        from cw.models import CwState

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._write_api_error_transcript(home, worktree)
        save_state(CwState(sessions=[self._make_session(tmp_path, worktree)]))

        report = run_doctor(reap=False)
        rendered = json.loads(format_report_json(report))

        (finding,) = self._class8_findings(report)
        (rendered_finding,) = [
            f
            for f in rendered["wedge_findings"]
            if f["wedge_class"] == "wedge/active-daemon-stale-no-sentinel"
        ]
        assert rendered_finding["recipe"] == finding.recipe
        assert "cw spawn close --confirmed-dead stuck-sess-1" in finding.recipe

    def test_recipe_fails_open_without_transcript_records(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A blank-line-only transcript: both commands, no last-record clause."""
        import os
        from datetime import timedelta

        from cw.config import save_state
        from cw.models import CwState

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        transcript = _write_transcript_records(home, worktree, [])
        transcript.write_text("\n\n")
        stale = (datetime.now(UTC) - timedelta(minutes=50)).timestamp()
        os.utime(str(transcript), (stale, stale))
        save_state(CwState(sessions=[self._make_session(tmp_path, worktree)]))

        report = run_doctor(reap=False)

        (finding,) = self._class8_findings(report)
        assert finding.recipe == (
            f"{self._RECIPE_BASE}{self._RECIPE_LEAD}; flat 0.8h{self._RECIPE_REMEDY}"
        )
        assert "last record" not in finding.recipe

    def test_per_stage_floor_suppresses_false_positive(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A per-stage floor at/above the top threshold must not be ignored.

        Regression guard for the #2078 fix-cycle finding: the detector used
        to re-derive its threshold as ``liveness_buckets_minutes[-1]``,
        ignoring ``liveness_first_bucket_by_stage`` entirely. An IMPL session
        with a 100m floor is not yet stale at 50m by the canonical classifier
        (``_classify_liveness_bucket``) — the old code would have flagged and
        reaped it anyway since 50 >= the hardcoded top threshold of 45.
        """
        from cw.config import load_state, save_state
        from cw.dev_queue import save_dev_queue
        from cw.models import (
            CwState,
            DevQueueStore,
            OrchestratorConfig,
            QueueItemStatus,
            SessionStatus,
            Stage,
        )

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.load_orchestrator_config",
            lambda: OrchestratorConfig(
                liveness_first_bucket_by_stage={Stage.IMPL: 100}
            ),
        )

        sess = self._make_session(tmp_path, worktree, sid="floored-sess-1")
        save_state(CwState(sessions=[sess]))
        task = _make_ticket_task(
            ticket_id="floored-sess-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="floored-sess-1",
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "floored-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_degraded_config_fewer_than_three_buckets_never_flags(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A misconfigured 2-entry bucket list must never reach STALE_45M.

        Regression guard: the old code took ``thresholds[-1]`` as its
        staleness threshold, so a 2-entry ``[15, 30]`` list made 30m the
        "top" and would flag/reap a 35m-stale session. The canonical
        classifier (``_classify_liveness_bucket``) instead treats a config
        shorter than 3 entries as making STALE_45M unreachable — this
        detector must agree and never fire.
        """
        from cw.config import load_state, save_state
        from cw.models import CwState, OrchestratorConfig, SessionStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=35)

        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.load_orchestrator_config",
            lambda: OrchestratorConfig(liveness_buckets_minutes=[15, 30]),
        )

        sess = self._make_session(tmp_path, worktree, sid="degraded-sess-1")
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/active-daemon-stale-no-sentinel" not in classes

        state = load_state()
        updated = next(s for s in state.sessions if s.id == "degraded-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def _seed_stuck_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Seed the #2078 stuck-session shape (stale transcript, RUNNING row)."""
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.models import CwState, DevQueueStore, QueueItemStatus

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)
        sess = self._make_session(tmp_path, worktree, sid="stuck-sess-1")
        save_state(CwState(sessions=[sess]))
        task = _make_ticket_task(
            ticket_id="stuck-sess-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="stuck-sess-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

    def test_detector_skips_when_orchestrator_yaml_unreadable(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unreadable orchestrator.yaml skips detection (#2554).

        These findings feed ``cw doctor --reap``, so the detector must not fall
        back to default thresholds the operator did not set.
        """
        from cw.config import load_state
        from cw.dev_queue import load_dev_queue
        from cw.doctor.wedge import _check_wedge_active_daemon_stale_no_sentinel
        from cw.exceptions import ConfigValidationError

        self._seed_stuck_session(tmp_path, monkeypatch)

        control = _check_wedge_active_daemon_stale_no_sentinel(
            load_state(), load_dev_queue()
        )
        assert len(control) == 1

        def boom() -> object:
            msg = "x"
            raise ConfigValidationError(msg)

        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.load_orchestrator_config", boom
        )
        assert (
            _check_wedge_active_daemon_stale_no_sentinel(load_state(), load_dev_queue())
            == []
        )

    def test_run_doctor_reap_with_unreadable_orchestrator_yaml_reaps_nothing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--reap with an invalid-UTF-8 orchestrator.yaml reaps nothing (#2554)."""
        from cw.config import load_state, orchestrator_config_file
        from cw.models import SessionStatus

        _stub_claude_version_ok(monkeypatch)
        self._seed_stuck_session(tmp_path, monkeypatch)
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_bytes(INVALID_UTF8)

        report = run_doctor(reap=True)

        assert report.wedge_findings == []
        updated = next(s for s in load_state().sessions if s.id == "stuck-sess-1")
        assert updated.status == SessionStatus.ACTIVE

    def test_reap_audit_event_names_the_wedge_class(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SESSION_REAP_AUTHORIZED.proposed_action names this heuristic class.

        Regression guard for the #2078 fix-cycle finding: class-6
        (roster-absent, near-certain crash) and class-8 (inferred stale from
        this heuristic, can misfire per the per-stage-floor/degraded-config
        tests above) used to reap through the identical
        ``_reap_session_by_selector(session_id)`` call with no indication of
        which class fired, so a post-hoc investigator reading the audit trail
        couldn't tell them apart.
        """
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.events import read_events
        from cw.models import (
            CwState,
            DevQueueStore,
            OrchestratorEventType,
            QueueItemStatus,
        )

        home, _daemon = self._setup_common(tmp_path, monkeypatch)
        worktree = tmp_path / "wt"
        self._stamp_transcript(home, worktree, stale_minutes=50)

        sess = self._make_session(tmp_path, worktree, sid="audit-class-sess-1")
        save_state(CwState(sessions=[sess]))
        task = _make_ticket_task(
            ticket_id="audit-class-sess-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="audit-class-sess-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        run_doctor(reap=True)

        events = read_events(
            consumer="test-wedge-stale-audit-class",
            event_types=[OrchestratorEventType.SESSION_REAP_AUTHORIZED],
        )
        assert len(events) == 1, (
            f"Expected 1 SESSION_REAP_AUTHORIZED event, got {events}"
        )
        assert (
            events[0].payload["proposed_action"]
            == "wedge/active-daemon-stale-no-sentinel"
        )


_CLASS9 = "wedge/active-null-liveness-orphan"
_CLASS9_SID = "orphan01"
_BACKEND_UNRESOLVED_TEXT = "could not resolve its executor backend"


class TestWedgeActiveNullLivenessOrphan:
    """wedge/active-null-liveness-orphan (#2237): a DAEMON ACTIVE/IDLE session

    with no daemon surface AND no local-process liveness record, past its
    spawn grace, holding a ceiling slot no other detector can see. Advisory
    only (ADR-0014): the finding names ``cw spawn close <id>`` and nothing is
    mutated, even under ``--reap``. CODEX_BACKEND sessions are excluded
    silently (owned by codex_boot, #2285/#2307).
    """

    def _make_session(
        self,
        tmp_path: Path,
        *,
        sid: str = _CLASS9_SID,
        name: str | None = None,
        **overrides: object,
    ) -> Session:
        from cw.models import SessionPurpose, SessionStatus

        kwargs: dict[str, object] = {
            "id": sid,
            "name": name or f"client-a/auto-dev/{sid}",
            "client": "client-a",
            "purpose": SessionPurpose.IMPL,
            "status": SessionStatus.ACTIVE,
            "workspace_path": tmp_path / "ws",
            "worktree_path": tmp_path / "wt",
            "surface_ref": None,
            "local_liveness": None,
            "started_at": datetime(2026, 1, 1, tzinfo=UTC),
        }
        kwargs.update(overrides)
        return _make_daemon_session(**kwargs)

    def _make_task(
        self, *, ticket_id: str = _CLASS9_SID, session_id: str | None = _CLASS9_SID
    ) -> TicketTask:
        from cw.models import QueueItemStatus, Stage, TicketTask

        return TicketTask(
            ticket_id=ticket_id,
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            stage=Stage.REVIEW,
        )

    def _seed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        sessions: list[Session],
        tasks: list[TicketTask],
        *,
        backend: str | None = "claude-native",
    ) -> tuple[CwState, DevQueueStore]:
        """Persist *sessions*/*tasks*; write clients.yaml unless *backend* is None."""
        from cw.config import save_state
        from cw.dev_queue import save_dev_queue
        from cw.models import CwState, DevQueueStore

        if backend is not None:
            workspace = tmp_path / "ws"
            workspace.mkdir(exist_ok=True)
            write_clients_yaml(*review_backend_clients(workspace, backend))
        state = CwState(sessions=sessions)
        queue = DevQueueStore(tasks=tasks)
        save_state(state)
        save_dev_queue(queue)
        return state, queue

    def _check(self, state: CwState, queue: DevQueueStore) -> list[WedgeFinding]:
        from cw.doctor.wedge import _check_wedge_active_null_liveness_orphan

        return [
            f
            for f in _check_wedge_active_null_liveness_orphan(state, queue)
            if f.wedge_class == _CLASS9
        ]

    def _assert_untouched(self, *, sid: str = _CLASS9_SID) -> None:
        """Session still ACTIVE/IDLE and every RUNNING task still RUNNING."""
        from cw.config import load_state
        from cw.dev_queue import load_dev_queue
        from cw.models import QueueItemStatus, SessionStatus

        sess = next(s for s in load_state().sessions if s.id == sid)
        assert sess.status in (SessionStatus.ACTIVE, SessionStatus.IDLE)
        for task in load_dev_queue().tasks:
            assert task.status == QueueItemStatus.RUNNING

    def _stub_daemon(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from cw.native_daemon import FakeNativeDaemonClient

        roster_path = tmp_path / "roster.json"
        roster_path.write_text(
            json.dumps({"supervisorPid": 12345, "workers": {}}), encoding="utf-8"
        )
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness._ROSTER_PATH", roster_path
        )
        monkeypatch.setattr("cw.doctor.versions._ROSTER_PATH", roster_path)
        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.doctor.wedge.session_liveness.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", lambda: daemon
        )

    def test_null_liveness_orphan_advisory_finding_no_mutation(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End-to-end run_doctor(reap=True): finding surfaced, nothing mutated."""
        self._stub_daemon(tmp_path, monkeypatch)
        self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
        )

        report = run_doctor(reap=True)

        findings = [f for f in report.wedge_findings if f.wedge_class == _CLASS9]
        assert len(findings) == 1
        finding = findings[0]
        assert finding.session_id == _CLASS9_SID
        assert finding.ticket_id == _CLASS9_SID
        assert f"cw spawn close {_CLASS9_SID}" in finding.recipe
        assert "no liveness record past its spawn grace" in finding.recipe
        self._assert_untouched()

    def test_codex_backend_session_not_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
            backend="codex",
        )

        assert self._check(state, queue) == []

    @pytest.mark.parametrize(
        ("backend", "executor_name"),
        [("opencode", "opencode")],
    )
    def test_fire_and_forget_backend_recipe_names_stop_then_close(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        backend: str,
        executor_name: str,
    ) -> None:
        """opencode: ``cw spawn close`` alone leaves the process running
        (#2663), so the recipe names stopping it BEFORE the close."""
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
            backend=backend,
        )

        findings = self._check(state, queue)

        assert len(findings) == 1
        recipe = findings[0].recipe
        assert f"{executor_name} pid <pid>" in recipe
        assert "still names the worker" in recipe
        assert "If no page names a pid" in recipe
        assert "skip the stop step" in recipe
        assert recipe.index("stop that process") < recipe.index(
            f"cw spawn close {_CLASS9_SID}"
        )
        assert "`cw spawn close` alone does not stop the process" in recipe
        assert "second worker on the same worktree" in recipe
        assert "no liveness record past its spawn grace" in recipe
        self._assert_untouched()

    @pytest.mark.parametrize("backend", ["claude-native", "future-backend"])
    def test_non_fire_and_forget_recipe_is_close_only(
        self, tmp_config_dir: Path, tmp_path: Path, backend: str
    ) -> None:
        """claude-native (and a backend this map does not know) keep the
        close-only recipe: ``cw spawn close`` does stop a surface-backed worker."""
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
            backend=backend,
        )

        findings = self._check(state, queue)

        assert len(findings) == 1
        recipe = findings[0].recipe
        assert f"Run: cw spawn close {_CLASS9_SID}" in recipe
        assert "stop that process" not in recipe
        assert "alone does not stop" not in recipe
        self._assert_untouched()

    def test_local_liveness_present_not_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.models import LocalLivenessHandle

        sess = self._make_session(
            tmp_path,
            local_liveness=LocalLivenessHandle(pid=4242, start_time_ns=1),
        )
        state, queue = self._seed(tmp_config_dir, tmp_path, [sess], [self._make_task()])

        assert self._check(state, queue) == []

    def test_surface_ref_present_not_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        sess = self._make_session(tmp_path, surface_ref="abc123")
        state, queue = self._seed(tmp_config_dir, tmp_path, [sess], [self._make_task()])

        assert self._check(state, queue) == []

    def test_within_grace_window_not_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        sess = self._make_session(tmp_path, started_at=datetime.now(UTC))
        state, queue = self._seed(tmp_config_dir, tmp_path, [sess], [self._make_task()])

        assert self._check(state, queue) == []

    def test_orchestrate_purpose_not_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.models import SessionPurpose

        sess = self._make_session(tmp_path, purpose=SessionPurpose.ORCHESTRATE)
        state, queue = self._seed(tmp_config_dir, tmp_path, [sess], [self._make_task()])

        assert self._check(state, queue) == []

    def _assert_backend_unresolved(
        self, findings: list[WedgeFinding], *, ticket_id: str | None = _CLASS9_SID
    ) -> None:
        assert len(findings) == 1
        finding = findings[0]
        assert finding.session_id == _CLASS9_SID
        assert finding.ticket_id == ticket_id
        assert _BACKEND_UNRESOLVED_TEXT in finding.recipe
        assert f"cw spawn close {_CLASS9_SID}" in finding.recipe
        assert "stop that process" not in finding.recipe

    def test_unresolvable_task_advisory_finding(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        state, queue = self._seed(
            tmp_config_dir, tmp_path, [self._make_session(tmp_path)], []
        )

        findings = self._check(state, queue)

        self._assert_backend_unresolved(findings)
        assert "no RUNNING task" in findings[0].recipe
        self._assert_untouched()

    def test_unresolvable_client_advisory_finding(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
            backend=None,
        )

        findings = self._check(state, queue)

        self._assert_backend_unresolved(findings)
        assert "no clients.yaml entry" in findings[0].recipe
        self._assert_untouched()

    def test_broken_clients_yaml_degrades_to_advisory_finding(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A clients.yaml load failure never crashes doctor; it degrades to {}."""
        from cw.exceptions import CwError

        def _broken() -> dict[str, ClientConfig]:
            msg = "clients.yaml: invalid"
            raise CwError(msg)

        monkeypatch.setattr("cw.doctor._deps.load_clients", _broken)
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
        )

        findings = self._check(state, queue)

        self._assert_backend_unresolved(findings)
        assert "no clients.yaml entry" in findings[0].recipe

    def test_wrong_running_task_matched_advisory_finding(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A RUNNING row for the same (ticket, client) owned by ANOTHER session
        is an identity mismatch -> backend unresolved, never a false match."""
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task(session_id="someone-else")],
            backend="codex",
        )

        findings = self._check(state, queue)

        self._assert_backend_unresolved(findings)
        assert "belongs to a different session" in findings[0].recipe
        self._assert_untouched()

    def test_idle_status_also_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.models import SessionStatus

        sess = self._make_session(tmp_path, status=SessionStatus.IDLE)
        state, queue = self._seed(tmp_config_dir, tmp_path, [sess], [self._make_task()])

        findings = self._check(state, queue)

        assert len(findings) == 1
        assert f"cw spawn close {_CLASS9_SID}" in findings[0].recipe
        self._assert_untouched()

    def test_non_daemon_origin_not_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.models import SessionOrigin

        sess = self._make_session(tmp_path, origin=SessionOrigin.USER)
        state, queue = self._seed(tmp_config_dir, tmp_path, [sess], [self._make_task()])

        assert self._check(state, queue) == []

    def test_reap_wedge_findings_leaves_class9_untouched(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Neither daemon_reap_findings nor running_ticket_ids acts on class-9."""
        from cw.config import state_file
        from cw.doctor.wedge import _reap_wedge_findings

        self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path)],
            [self._make_task()],
        )
        finding = WedgeFinding(
            wedge_class=_CLASS9,
            session_id=_CLASS9_SID,
            ticket_id=_CLASS9_SID,
            recipe="advisory",
            state_file=str(state_file()),
        )

        _reap_wedge_findings([finding])

        self._assert_untouched()

    def test_null_liveness_orphan_no_ticket_id_still_flagged(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A non-auto-dev/ name (plan-*/address-review-*) still surfaces (A8)."""
        from cw.reconcile import ticket_id_for_session

        name = f"client-a/plan-{_CLASS9_SID}"
        assert ticket_id_for_session(name) is None
        state, queue = self._seed(
            tmp_config_dir,
            tmp_path,
            [self._make_session(tmp_path, name=name)],
            [self._make_task()],
        )

        findings = self._check(state, queue)

        self._assert_backend_unresolved(findings, ticket_id=None)
        assert "session name does not encode a ticket id" in findings[0].recipe
        self._assert_untouched()


# ---------------------------------------------------------------------------
# TestWedgeLeakedDaemonWorker (#2480)
# ---------------------------------------------------------------------------


def _aged_started_at_ms() -> int:
    """Roster ``startedAt`` (epoch ms) ten leak-grace windows in the past (#2670)."""
    from cw.reconcile.leaked_workers import LEAKED_WORKER_GRACE_SECONDS

    aged = datetime.now(UTC) - timedelta(seconds=10 * LEAKED_WORKER_GRACE_SECONDS)
    return int(aged.timestamp() * 1000)


class TestWedgeLeakedDaemonWorker:
    """wedge/leaked-daemon-worker: a roster worker whose owning cw session is
    terminal or absent -- the #2480 completion-path leak. Detected by
    ``_check_wedge_leaked_daemon_worker`` and cleared under ``--reap`` via
    the shared ``cw.reconcile.leaked_workers`` authority."""

    def _patch_daemon(
        self, monkeypatch: pytest.MonkeyPatch, daemon: FakeNativeDaemonClient
    ) -> None:
        """Both chokepoints must see the SAME fake: the wedge detector/reap
        branch (``get_native_daemon_client`` in ``cw.doctor.wedge.orphans``
        for the detector and ``cw.doctor.wedge.reap`` for the sweep) and the
        unconditional reconcile-pass sweep ``--reap`` also triggers via
        ``_check_reconcile`` (``cw.reconcile._deps.get_native_daemon_client``)."""
        monkeypatch.setattr(
            "cw.doctor.wedge.orphans.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.doctor.wedge.reap.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", lambda: daemon
        )

    def _stub_reconcile_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub the doctor's unconditional reconcile pass (``_check_reconcile``).

        ``run_doctor(reap=True)`` runs the wedge reap AND that pass against the
        same fake daemon, and the pass stops the same evidenced orphans. Without
        this stub a wrong ``clients``/``now`` in the wedge reap sweep stays
        invisible, because the reconcile pass still issues the stops. With it,
        only the wedge reap can stop a worker."""
        monkeypatch.setattr(
            "cw.doctor.core._check_reconcile",
            lambda: CheckResult("reconciliation", ok=True, detail="stubbed"),
        )

    def test_completed_session_worker_detected_and_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.config import save_state
        from cw.events import read_events
        from cw.models import CwState, OrchestratorEventType, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        short_id = daemon.seed_live_worker(tmp_path / "leaked-wt")
        self._patch_daemon(monkeypatch, daemon)

        sess = _make_daemon_session(
            id="done0001",
            name="client-a/auto-dev/GEN-42",
            client="client-a",
            status=SessionStatus.COMPLETED,
            surface_ref=short_id,
            worktree_path=None,
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/leaked-daemon-worker" in classes
        assert daemon.stop_calls == [short_id]

        events = read_events(
            consumer="test_leaked_daemon_worker_reap",
            event_types=[OrchestratorEventType.DAEMON_LEAKED_WORKER_STOPPED],
        )
        assert len(events) == 1
        assert events[0].payload["short_id"] == short_id
        assert events[0].payload["ticket_id"] == "GEN-42"

    def test_sessionless_worker_detected_and_reaped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A roster worker with NO matching cw session is leaked when evidenced
        orphaned: old enough and inside a configured client's worktree base (#2670)."""
        from cw.events import read_events
        from cw.models import OrchestratorEventType
        from cw.native_daemon import FakeNativeDaemonClient

        write_clients_yaml(
            ClientSpec(
                "client-a", workspace_path=tmp_path / "ws", worktree_base=tmp_path
            )
        )
        daemon = FakeNativeDaemonClient()
        short_id = daemon.seed_live_worker(
            tmp_path / "leaked-wt", started_at_ms=_aged_started_at_ms()
        )
        self._patch_daemon(monkeypatch, daemon)
        self._stub_reconcile_pass(monkeypatch)

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/leaked-daemon-worker" in classes
        assert daemon.stop_calls == [short_id]

        events = read_events(
            consumer="test_leaked_daemon_worker_sessionless_reap",
            event_types=[OrchestratorEventType.DAEMON_LEAKED_WORKER_STOPPED],
        )
        assert len(events) == 1
        assert events[0].payload["session_id"] is None

    def test_live_session_worker_not_flagged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A worker whose session is still ACTIVE/IDLE/BACKGROUNDED is not a
        leak -- it must never be surfaced or stopped."""
        from cw.config import save_state
        from cw.models import CwState, SessionStatus
        from cw.native_daemon import FakeNativeDaemonClient

        daemon = FakeNativeDaemonClient()
        short_id = daemon.seed_live_worker(tmp_path / "live-wt")
        self._patch_daemon(monkeypatch, daemon)

        sess = _make_daemon_session(
            id="live0001",
            name="client-a/auto-dev/GEN-1",
            client="client-a",
            status=SessionStatus.IDLE,
            surface_ref=short_id,
            worktree_path=None,
        )
        save_state(CwState(sessions=[sess]))

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/leaked-daemon-worker" not in classes
        assert daemon.stop_calls == []

    def test_finding_surfaced_without_reap(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A plain `cw doctor` (no --reap) still surfaces the leak for
        visibility, but never stops it."""
        from cw.native_daemon import FakeNativeDaemonClient

        write_clients_yaml(
            ClientSpec(
                "client-a", workspace_path=tmp_path / "ws", worktree_base=tmp_path
            )
        )
        daemon = FakeNativeDaemonClient()
        daemon.seed_live_worker(
            tmp_path / "leaked-wt", started_at_ms=_aged_started_at_ms()
        )
        self._patch_daemon(monkeypatch, daemon)

        report = run_doctor(reap=False)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/leaked-daemon-worker" in classes
        assert daemon.stop_calls == []

    def test_unevidenced_unrecorded_workers_are_neither_found_nor_stopped(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2670 parity: a young in-base worker (spawn race) and an old worker
        outside every cw base produce no finding and no stop under --reap."""
        from cw.native_daemon import FakeNativeDaemonClient

        write_clients_yaml(
            ClientSpec(
                "client-a",
                workspace_path=tmp_path / "ws",
                worktree_base=tmp_path / "wt",
            )
        )
        daemon = FakeNativeDaemonClient()
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        daemon.seed_live_worker(tmp_path / "wt" / "young", started_at_ms=now_ms - 5_000)
        daemon.seed_live_worker(
            tmp_path / "elsewhere", started_at_ms=_aged_started_at_ms()
        )
        self._patch_daemon(monkeypatch, daemon)

        report = run_doctor(reap=True)

        classes = [f.wedge_class for f in report.wedge_findings]
        assert "wedge/leaked-daemon-worker" not in classes
        assert daemon.stop_calls == []

    def _seed_terminal_session_worker(
        self, daemon: FakeNativeDaemonClient, worktree: Path
    ) -> str:
        """Seed a roster worker named by a COMPLETED session; return its short id."""
        from cw.config import save_state
        from cw.models import CwState, SessionStatus

        short_id = daemon.seed_live_worker(worktree)
        save_state(
            CwState(
                sessions=[
                    _make_daemon_session(
                        id="done0001",
                        name="client-a/auto-dev/GEN-42",
                        client="client-a",
                        status=SessionStatus.COMPLETED,
                        surface_ref=short_id,
                        worktree_path=None,
                    )
                ]
            )
        )
        return short_id

    def test_no_clients_yaml_spares_old_unrecorded_worker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2670 parity: with no clients.yaml there is no worktree base to be
        evidenced against, so an old unrecorded worker is neither found nor
        stopped; a COMPLETED-session worker in the same run still is."""
        from cw.config import clients_file
        from cw.native_daemon import FakeNativeDaemonClient

        assert not clients_file().exists()
        daemon = FakeNativeDaemonClient()
        old_ms = ms_of(datetime.now(UTC) - timedelta(hours=1))
        unrecorded = daemon.seed_live_worker(
            tmp_path / "wt" / "old", started_at_ms=old_ms
        )
        terminal = self._seed_terminal_session_worker(daemon, tmp_path / "done-wt")
        self._patch_daemon(monkeypatch, daemon)

        report = run_doctor(reap=True)

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/leaked-daemon-worker"
        ]
        assert findings
        assert unrecorded not in {f.daemon_short_id for f in findings}
        assert daemon.stop_calls == [terminal]

    def test_malformed_clients_yaml_degrades_to_spare_unrecorded(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2670 parity: an unparseable clients.yaml must not crash the reap or
        produce an absent-arm finding; the old unrecorded worker is spared and
        the terminal-session worker is still reaped (so ``has_leaked`` is true
        and the reap path's clients-degrade branch runs)."""
        from cw.config import clients_file
        from cw.native_daemon import FakeNativeDaemonClient

        path = clients_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("clients: [unclosed\n  - : :\n")
        # The doctor's unconditional reconcile pass loads clients on several
        # paths and lets a raw yaml error escape (pre-existing, not #2670's
        # surface). Stub that whole check so the detector and the reap, the
        # surfaces under test, keep reading the real malformed file.
        self._stub_reconcile_pass(monkeypatch)
        daemon = FakeNativeDaemonClient()
        old_ms = ms_of(datetime.now(UTC) - timedelta(hours=1))
        unrecorded = daemon.seed_live_worker(
            tmp_path / "wt" / "old", started_at_ms=old_ms
        )
        terminal = self._seed_terminal_session_worker(daemon, tmp_path / "done-wt")
        self._patch_daemon(monkeypatch, daemon)

        report = run_doctor(reap=True)

        findings = [
            f
            for f in report.wedge_findings
            if f.wedge_class == "wedge/leaked-daemon-worker"
        ]
        assert unrecorded not in {f.daemon_short_id for f in findings}
        assert daemon.stop_calls == [terminal]

    def test_finding_set_equals_reap_stop_set(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2670 parity: detector and reap share one predicate. An evidenced
        orphan and a terminal-session worker are both found and stopped; the
        young worker is neither."""
        from cw.native_daemon import FakeNativeDaemonClient

        write_clients_yaml(
            ClientSpec(
                "client-a",
                workspace_path=tmp_path / "ws",
                worktree_base=tmp_path / "wt",
            )
        )
        daemon = FakeNativeDaemonClient()
        now = datetime.now(UTC)
        orphan = daemon.seed_live_worker(
            tmp_path / "wt" / "orphan",
            started_at_ms=ms_of(now - timedelta(hours=1)),
        )
        young = daemon.seed_live_worker(
            tmp_path / "wt" / "young",
            started_at_ms=ms_of(now - timedelta(seconds=5)),
        )
        terminal = self._seed_terminal_session_worker(daemon, tmp_path / "done-wt")
        self._patch_daemon(monkeypatch, daemon)
        self._stub_reconcile_pass(monkeypatch)

        report = run_doctor(reap=True)

        found = {
            f.daemon_short_id
            for f in report.wedge_findings
            if f.wedge_class == "wedge/leaked-daemon-worker"
        }
        assert found == {orphan, terminal}
        assert set(daemon.stop_calls) == found
        assert young not in found
        assert young not in daemon.stop_calls


# ---------------------------------------------------------------------------
# TestCheckInboxSize (issue #856)
# ---------------------------------------------------------------------------


class TestCheckInboxSize:
    """Tests for _check_inbox_size — warns when events/inbox.jsonl grows large."""

    def test_inbox_absent_ok(self, tmp_events_dir: Path) -> None:
        """No inbox file → ok=True, nothing to warn about."""
        from cw.doctor import _check_inbox_size

        result = _check_inbox_size()
        assert result.ok is True

    def test_inbox_size_under_threshold_ok(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Inbox present but under both thresholds → ok=True."""
        from cw.doctor import _check_inbox_size
        from cw.models import OrchestratorConfig

        (tmp_events_dir / "inbox.jsonl").write_text('{"a": 1}\n')
        monkeypatch.setattr(
            "cw.doctor._shared.load_orchestrator_config",
            lambda: OrchestratorConfig(
                inbox_size_warn_bytes=1_000_000, inbox_line_count_warn=1_000
            ),
        )
        result = _check_inbox_size()
        assert result.ok is True

    def test_inbox_size_over_threshold_warns(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Byte size over threshold → ok=False, detail names it and suggests prune."""
        from cw.doctor import _check_inbox_size
        from cw.models import OrchestratorConfig

        (tmp_events_dir / "inbox.jsonl").write_text('{"a": 1}\n' * 5)
        monkeypatch.setattr(
            "cw.doctor._shared.load_orchestrator_config",
            lambda: OrchestratorConfig(
                inbox_size_warn_bytes=1, inbox_line_count_warn=1_000
            ),
        )
        result = _check_inbox_size()
        assert result.ok is False
        assert "cw event prune" in result.detail

    def test_inbox_line_count_over_threshold_warns(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Line count over threshold → ok=False, detail names it and suggests prune."""
        from cw.doctor import _check_inbox_size
        from cw.models import OrchestratorConfig

        (tmp_events_dir / "inbox.jsonl").write_text('{"a": 1}\n' * 5)
        monkeypatch.setattr(
            "cw.doctor._shared.load_orchestrator_config",
            lambda: OrchestratorConfig(
                inbox_size_warn_bytes=1_000_000, inbox_line_count_warn=2
            ),
        )
        result = _check_inbox_size()
        assert result.ok is False
        assert "cw event prune" in result.detail

    def test_inbox_check_registered_in_run_doctor(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """run_doctor() includes the inbox-size check."""
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        names = {c.name for c in report.checks}
        assert "inbox-size" in names

    def test_stop_hook_scope_check_registered_in_run_doctor(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """run_doctor() includes the #2226 user-level Stop-hook scope check.

        The autouse tmp_config_dir fixture points
        ``user_level_hooks._CLAUDE_HOME`` at an empty tmp dir, so a clean host
        is the baseline here regardless of the operator's real ~/.claude.
        """
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        by_name = {c.name: c for c in report.checks}
        assert "stop-hook-scope" in by_name
        assert by_name["stop-hook-scope"].ok is True
        assert by_name["stop-hook-scope"].warn is False

    def test_stop_hook_scope_warn_in_json_report(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A seeded user-level Stop hook surfaces as warn=true, ok=true in JSON."""
        from cw.doctor import format_report_json

        _stub_claude_version_ok(monkeypatch)
        _seed_user_level_stop_hook(monkeypatch, tmp_path)

        payload = json.loads(format_report_json(run_doctor()))
        entry = next(c for c in payload["checks"] if c["name"] == "stop-hook-scope")
        assert entry["warn"] is True
        assert entry["ok"] is True

    def test_doctor_json_exits_zero_with_stop_hook_warn(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """WARN never fails doctor's exit code — the check is perf hygiene."""
        _stub_claude_version_ok(monkeypatch)
        _seed_user_level_stop_hook(monkeypatch, tmp_path)

        result = CliRunner().invoke(main, ["doctor", "--json"])

        assert result.exit_code == 0
        assert "stop-hook-scope" in result.output

    def test_bad_orchestrator_config_degrades_instead_of_raising(
        self, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A typo'd orchestrator.yaml must not crash _check_inbox_size via an
        unguarded load_orchestrator_config() call — it degrades to
        OrchestratorConfig() defaults instead (#1200). Without this guard, a
        raised ConfigValidationError here would propagate out of run_doctor()
        before the correct _check_orchestrator_config() ok=False result is
        ever printed, defeating the ticket's own acceptance criterion."""
        from cw.doctor import _check_inbox_size
        from cw.exceptions import ConfigValidationError

        (tmp_events_dir / "inbox.jsonl").write_text('{"a": 1}\n')

        error_msg = "simulated bad orchestrator.yaml"

        def fake_load_orchestrator_config() -> object:
            raise ConfigValidationError(error_msg)

        monkeypatch.setattr(
            "cw.doctor._shared.load_orchestrator_config",
            fake_load_orchestrator_config,
        )
        result = _check_inbox_size()
        assert isinstance(result, CheckResult)
        assert result.ok is True


# ---------------------------------------------------------------------------
# TestCheckSessionsSize (issue #1999)
# ---------------------------------------------------------------------------


def _patch_sessions_threshold(monkeypatch: pytest.MonkeyPatch, warn_bytes: int) -> None:
    """Point _shared.load_orchestrator_config at a given sessions threshold."""
    from cw.models import OrchestratorConfig

    cfg = OrchestratorConfig(sessions_size_warn_bytes=warn_bytes)
    monkeypatch.setattr("cw.doctor._shared.load_orchestrator_config", lambda: cfg)


class _UnstatablePath:
    """Stand-in for state_file()'s Path whose stat() raises PermissionError.

    Patching ``Path.stat`` globally would break ``exists()`` and every other
    caller, so the check gets this narrow stub through ``state_file`` instead.
    """

    def stat(self) -> object:
        message = "simulated permission denied"
        raise PermissionError(message)

    def __str__(self) -> str:
        return "/unstatable/sessions.json"


class TestCheckSessionsSize:
    """Tests for _check_sessions_size — nudges toward `cw session prune` (#1999)."""

    def test_sessions_file_absent_ok(self, tmp_config_dir: Path) -> None:
        """No sessions.json → ok=True, no warn, nothing to nudge about."""
        from cw.doctor import _check_sessions_size

        result = _check_sessions_size()
        assert result.name == "sessions-size"
        assert result.ok is True
        assert result.warn is False
        assert "no sessions" in result.detail

    def test_under_threshold_ok(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """File under the threshold → ok=True, warn=False, detail has the size."""
        from cw.config import state_file
        from cw.doctor import _check_sessions_size

        state_file().write_text('{"sessions": []}')
        size_bytes = state_file().stat().st_size
        _patch_sessions_threshold(monkeypatch, 1_000_000)

        result = _check_sessions_size()
        assert result.ok is True
        assert result.warn is False
        assert str(size_bytes) in result.detail

    def test_over_threshold_warns(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Over threshold → advisory WARN (ok=True), names field and prune."""
        from cw.config import state_file
        from cw.doctor import _check_sessions_size

        state_file().write_text('{"sessions": []}')
        _patch_sessions_threshold(monkeypatch, 1)

        result = _check_sessions_size()
        assert result.ok is True
        assert result.warn is True
        assert "sessions_size_warn_bytes" in result.detail
        assert "cw session prune" in result.detail

    def test_exactly_at_threshold_ok(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Size equal to the threshold does not warn (strict >)."""
        from cw.config import state_file
        from cw.doctor import _check_sessions_size

        state_file().write_text('{"sessions": []}')
        _patch_sessions_threshold(monkeypatch, state_file().stat().st_size)

        result = _check_sessions_size()
        assert result.ok is True
        assert result.warn is False

    def test_read_only_does_not_load_or_mutate_state(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stat-only: no load_state() parse, no rewrite, no archive/backup file."""
        from cw.config import state_dir, state_file
        from cw.doctor import _check_sessions_size

        state_file().write_text('{"sessions": []}' + " " * 100)
        before = state_file().read_bytes()
        _patch_sessions_threshold(monkeypatch, 1)

        error_msg = "load_state must not be called by the sessions-size check"

        def fail_load_state() -> object:
            raise AssertionError(error_msg)

        monkeypatch.setattr("cw.doctor.config_checks.load_state", fail_load_state)

        result = _check_sessions_size()
        assert result.warn is True
        assert state_file().read_bytes() == before
        assert list(state_dir().glob("sessions.*.json")) == []

    def test_bad_orchestrator_config_degrades_instead_of_raising(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A bad orchestrator.yaml degrades to defaults rather than raising (#1200)."""
        from cw.config import state_file
        from cw.doctor import _check_sessions_size
        from cw.exceptions import ConfigValidationError

        state_file().write_text("{}")
        error_msg = "simulated bad orchestrator.yaml"

        def fake_load_orchestrator_config() -> object:
            raise ConfigValidationError(error_msg)

        monkeypatch.setattr(
            "cw.doctor._shared.load_orchestrator_config",
            fake_load_orchestrator_config,
        )
        result = _check_sessions_size()
        assert isinstance(result, CheckResult)
        assert result.ok is True
        assert result.warn is False

    def test_stat_oserror_degrades_to_warn(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stat failure other than 'absent' warns instead of crashing doctor."""
        from cw.doctor import _check_sessions_size

        monkeypatch.setattr("cw.doctor.config_checks.state_file", _UnstatablePath)

        result = _check_sessions_size()
        assert result.ok is True
        assert result.warn is True
        assert "PermissionError" in result.detail

    def test_sessions_size_check_registered_in_run_doctor(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """run_doctor() includes the sessions-size check."""
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        assert "sessions-size" in {c.name for c in report.checks}

    def test_sessions_size_warn_in_json_report_exit_zero(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """WARN never fails doctor's exit code — the check is perf hygiene."""
        from cw.models import SessionStatus

        _stub_claude_version_ok(monkeypatch)
        _seed_sessions(_make_daemon_session(status=SessionStatus.COMPLETED))
        _patch_sessions_threshold(monkeypatch, 1)

        result = CliRunner().invoke(main, ["doctor", "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.output)
        entry = next(c for c in payload["checks"] if c["name"] == "sessions-size")
        assert entry["warn"] is True
        assert entry["ok"] is True


def test_session_outcomes_check_registered_in_run_doctor(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2840: run_doctor() includes the advisory session-outcomes check."""
    _stub_claude_version_ok(monkeypatch)
    report = run_doctor()
    by_name = {c.name: c for c in report.checks}
    assert "session-outcomes" in by_name
    assert by_name["session-outcomes"].ok is True


def test_sessions_auto_prune_check_registered_in_run_doctor(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2965: run_doctor() includes the sessions-auto-prune check."""
    _stub_claude_version_ok(monkeypatch)
    report = run_doctor()
    assert "sessions-auto-prune" in {c.name for c in report.checks}


def test_sessions_auto_prune_in_json_report_ok_true(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2965: the advisory check reports ok=true in the --json report."""
    _stub_claude_version_ok(monkeypatch)

    result = CliRunner().invoke(main, ["doctor", "--json"])

    payload = json.loads(result.output)
    entry = next(c for c in payload["checks"] if c["name"] == "sessions-auto-prune")
    assert entry["ok"] is True


def test_start_context_check_registered_in_run_doctor(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4102: run_doctor() includes the advisory start-context check."""
    _stub_claude_version_ok(monkeypatch)
    report = run_doctor()
    by_name = {c.name: c for c in report.checks}
    assert "start-context" in by_name
    assert by_name["start-context"].ok is True
    assert by_name["start-context"].warn is False


def test_start_context_in_json_report_ok_true_exit_zero(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4102: start-context lines are ok=true, warn=false and never change exit."""
    from cw.models import SessionStatus, Stage

    _stub_claude_version_ok(monkeypatch)
    now = datetime.now(UTC)
    _seed_sessions(
        _make_daemon_session(
            id="sc-1",
            client="acme",
            lane="fast",
            stage=Stage.IMPL,
            status=SessionStatus.COMPLETED,
            usage=_usage(1, 1).model_copy(update={"start_context_tokens": 41_200}),
            started_at=now - timedelta(hours=2),
            completed_at=now - timedelta(hours=1),
        ),
    )

    result = CliRunner().invoke(main, ["doctor", "--json"])

    payload = json.loads(result.output)
    entry = next(
        c for c in payload["checks"] if c["name"] == "start-context/acme/fast/impl"
    )
    assert entry["ok"] is True
    assert entry["warn"] is False
    assert "41,200" in entry["detail"]


def test_event_archives_check_registered_in_run_doctor(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4026: run_doctor() includes the event-archives check."""
    _stub_claude_version_ok(monkeypatch)
    report = run_doctor()
    assert "event-archives" in {c.name for c in report.checks}


def test_event_archives_in_json_report_ok_true(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4026: the advisory check reports ok=true in the --json report."""
    _stub_claude_version_ok(monkeypatch)

    result = CliRunner().invoke(main, ["doctor", "--json"])

    payload = json.loads(result.output)
    entry = next(c for c in payload["checks"] if c["name"] == "event-archives")
    assert entry["ok"] is True
    assert entry["warn"] is False
    assert "retention 30d" in entry["detail"]


def _lock_hold_marker(stage: str, at: datetime) -> str:
    """A raw capped-marker line as the lock-hold sidecar writer emits it."""
    return json.dumps(
        {
            "kind": "capped",
            "stage": stage,
            "at": at.isoformat(),
            "cap_bytes": 1_048_576,
            "ceiling_bytes": 2_097_152,
            "detail": "seeded",
        }
    )


class TestCheckLockHolds:
    """Tests for _check_lock_holds — completed sessions/dev-queue holds (#2637)."""

    def test_no_records_ok_and_explains_the_window(self, tmp_config_dir: Path) -> None:
        from cw.doctor import _check_lock_holds

        result = _check_lock_holds()
        assert result.name == "lock-holds"
        assert result.ok is True
        assert result.warn is False
        assert "no records found" in result.detail
        assert "last 1h" in result.detail
        assert "0.25s" in result.detail
        assert "DEBUG on logger cw._lock_hold" in result.detail
        assert result.detail.endswith("(completed holds only)")

    def test_long_sessions_hold_warns_with_caller_age_cap_and_size(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_lock_holds

        now = datetime.now(UTC)
        _seed_lock_holds(
            {
                "at": now - timedelta(minutes=14),
                "held_s": 12.4,
                "state_io_s": 9.0,
                "state_bytes": 28_000_000,
                "caller": "cw.dispatch.tick:dispatch_tick",
            }
        )

        result = _check_lock_holds()
        assert result.ok is True
        assert result.warn is True
        assert "cw.dispatch.tick:dispatch_tick" in result.detail
        assert "14m ago" in result.detail
        assert "at least 1 recorded (cap 1 MiB/day)" in result.detail
        assert "aggregate state load/save 73%" in result.detail
        assert "sessions.json 28000000B" in result.detail
        assert result.detail.endswith("(completed holds only)")

    def test_short_holds_do_not_warn(self, tmp_config_dir: Path) -> None:
        from cw.doctor import _check_lock_holds

        _seed_lock_holds({"held_s": 0.4, "state_io_s": 0.1})

        result = _check_lock_holds()
        assert result.ok is True
        assert result.warn is False
        assert "at least 1 recorded" in result.detail

    def test_dominating_state_io_adds_the_prune_pointer(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_lock_holds

        _seed_lock_holds(
            {"held_s": 10.0, "state_io_s": 6.0}, {"held_s": 10.0, "state_io_s": 4.0}
        )

        result = _check_lock_holds()
        assert "state load/save dominates recorded sessions holds" in result.detail
        assert "cw session prune" in result.detail
        assert "Reading lock-hold numbers" in result.detail

    def test_aggregate_not_longest_ratio_decides(self, tmp_config_dir: Path) -> None:
        """R2 seed: longest io-carrying record's own ratio 0.75, aggregate 9/40."""
        from cw.doctor import _check_lock_holds

        _seed_lock_holds(
            {"held_s": 12.0, "state_io_s": 9.0},
            {"held_s": 10.0, "state_io_s": 0.0},
            {"held_s": 10.0, "state_io_s": 0.0},
            {"held_s": 8.0, "state_io_s": 0.0},
            {"held_s": 100.0, "state_io_s": None},
        )

        result = _check_lock_holds()
        assert result.warn is True
        assert "aggregate state load/save 22%" in result.detail
        assert "cw session prune" not in result.detail

    def test_dev_queue_only_prints_na_and_no_advisory(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_lock_holds

        _seed_lock_holds({"lock": "dev_queue", "held_s": 15.0})

        result = _check_lock_holds()
        assert result.warn is True
        assert "dev_queue 15.0s" in result.detail
        assert "n/a" in result.detail
        assert "cw session prune" not in result.detail

    def test_wait_only_record_warns_and_names_the_wait(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.doctor import _check_lock_holds

        _seed_lock_holds(
            {"held_s": 0.01, "waited_s": 30.0, "caller": "cw.reconcile:reconcile"}
        )

        result = _check_lock_holds()
        assert result.warn is True
        assert "longest wait 30.0s (cw.reconcile:reconcile" in result.detail

    @pytest.mark.parametrize(
        ("stage", "ceiling_text"),
        [("cap", False), ("ceiling", True)],
    )
    def test_capped_marker_says_counts_are_lower_bounds(
        self, tmp_config_dir: Path, stage: str, ceiling_text: bool
    ) -> None:
        from cw.doctor import _check_lock_holds

        _seed_lock_holds(
            {"held_s": 1.0}, raw_lines=[_lock_hold_marker(stage, datetime.now(UTC))]
        )

        result = _check_lock_holds()
        assert "record cap reached; counts are lower bounds" in result.detail
        assert ("nothing more is recorded today" in result.detail) is ceiling_text

    def test_stale_marker_is_ignored(self, tmp_config_dir: Path) -> None:
        from cw.doctor import _check_lock_holds

        stale = datetime.now(UTC) - timedelta(days=2)
        _seed_lock_holds(
            {"held_s": 1.0}, raw_lines=[_lock_hold_marker("ceiling", stale)]
        )

        result = _check_lock_holds()
        assert "record cap reached" not in result.detail

    def test_malformed_lines_degrade_to_ok(self, tmp_config_dir: Path) -> None:
        from cw.doctor import _check_lock_holds

        _seed_lock_holds(raw_lines=["not json", "[]", '{"lock": 3}'])

        result = _check_lock_holds()
        assert result.ok is True
        assert "no records found" in result.detail

    def test_unreadable_sink_degrades_to_ok(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_lock_holds

        not_a_dir = tmp_path / "regular-file"
        not_a_dir.write_text("")
        monkeypatch.setattr("cw.doctor.lock_holds.state_dir", lambda: not_a_dir)

        result = _check_lock_holds()
        assert result.ok is True
        assert result.warn is False

    def test_never_loads_state(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor import _check_lock_holds

        error_msg = "load_state must not be called by the lock-holds check"

        def fail_load_state() -> object:
            raise AssertionError(error_msg)

        monkeypatch.setattr("cw.config.load_state", fail_load_state)
        _seed_lock_holds({"held_s": 11.0})

        assert _check_lock_holds().warn is True

    def test_lock_holds_check_registered_in_run_doctor(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """run_doctor() includes the lock-holds check."""
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        assert "lock-holds" in {c.name for c in report.checks}

    def test_lock_holds_in_json_report_exit_zero(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A long hold is advisory: doctor's exit code is unchanged."""
        _stub_claude_version_ok(monkeypatch)
        _seed_lock_holds({"held_s": 20.0})

        result = CliRunner().invoke(main, ["doctor", "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.output)
        entry = next(c for c in payload["checks"] if c["name"] == "lock-holds")
        assert entry["ok"] is True
        assert entry["warn"] is True


# ---------------------------------------------------------------------------
# #1201 — review-recipe liveness + attention-state census doctor checks
# ---------------------------------------------------------------------------


def _patch_config_enabled(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:
    """Point cw.doctor.config_checks.load_orchestrator_config at an enabled config."""
    from cw.models import OrchestratorConfig

    kwargs.setdefault("review_recipes_enabled", True)
    cfg = OrchestratorConfig(**kwargs)
    monkeypatch.setattr("cw.doctor.config_checks.load_orchestrator_config", lambda: cfg)


def _cr_liveness_task(**kwargs: Any) -> TicketTask:
    """A changes_requested candidate row for the liveness check."""
    from tests.test_pr_hydrate import _pr_state
    from tests.test_reconcile_gate_recipes import _make_task

    kwargs.setdefault("pr_url", "https://github.com/acme/widgets/pull/1")
    kwargs.setdefault(
        "pr_state", _pr_state(state="OPEN", attention_state="changes_requested")
    )
    return _make_task(**kwargs)


def _liveness_clients() -> dict[str, ClientConfig]:
    from cw.models import LaneConfig
    from cw.reconcile.review_recipes import RECIPE_ADDRESS_REVIEW
    from tests.test_reconcile_gate_recipes import _client_with_lanes

    return {
        "acme": _client_with_lanes(
            LaneConfig(name="default", review_recipes={RECIPE_ADDRESS_REVIEW: True})
        )
    }


class TestCheckReviewRecipeLiveness:
    """_check_review_recipe_liveness warns on enabled recipes that never fired."""

    def test_master_switch_off_no_warn(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, OrchestratorConfig

        monkeypatch.setattr(
            "cw.doctor.config_checks.load_orchestrator_config",
            lambda: OrchestratorConfig(review_recipes_enabled=False),
        )
        save_dev_queue(DevQueueStore(tasks=[_cr_liveness_task()]))
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_candidates_unfired_warns(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        _patch_config_enabled(monkeypatch)
        save_dev_queue(
            DevQueueStore(tasks=[_cr_liveness_task(address_review_fired_at=None)])
        )
        results = _check_review_recipe_liveness(_liveness_clients())
        assert any(r.warn for r in results)

    def test_candidates_fired_no_warn(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        _patch_config_enabled(monkeypatch)
        # 2 hours ago — deliberately outside any old fixed window; still "fired".
        stamp = datetime(2026, 7, 17, 10, 0, tzinfo=UTC)
        save_dev_queue(
            DevQueueStore(tasks=[_cr_liveness_task(address_review_fired_at=stamp)])
        )
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_mixed_fired_and_unfired_in_same_group_no_warn(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        _patch_config_enabled(monkeypatch)
        stamp = datetime(2026, 7, 17, 10, 0, tzinfo=UTC)
        fired = _cr_liveness_task(
            ticket_id="GEN-1",
            pr_url="https://github.com/acme/widgets/pull/1",
            address_review_fired_at=stamp,
        )
        unfired = _cr_liveness_task(
            ticket_id="GEN-2",
            pr_url="https://github.com/acme/widgets/pull/2",
            address_review_fired_at=None,
        )
        save_dev_queue(DevQueueStore(tasks=[fired, unfired]))
        results = _check_review_recipe_liveness(_liveness_clients())
        # 1-of-2 fired in the same (client, lane, recipe) group is healthy.
        assert all(not r.warn for r in results)

    def test_un_hydrated_row_excluded_from_liveness(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore
        from tests.test_reconcile_gate_recipes import _make_task

        _patch_config_enabled(monkeypatch)
        # pr_url set (a hydration candidate) but pr_state not yet hydrated → the
        # row is skipped before any recipe grouping (no warn).
        task = _make_task(
            pr_url="https://github.com/acme/widgets/pull/9", pr_state=None
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_zero_candidates_no_warn(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        _patch_config_enabled(monkeypatch)
        save_dev_queue(DevQueueStore(tasks=[]))
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_disabled_recipe_not_checked(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, LaneConfig
        from tests.test_reconcile_gate_recipes import _client_with_lanes

        _patch_config_enabled(monkeypatch)
        # Lane does not enable the recipe → default-off floor → no candidate.
        clients = {"acme": _client_with_lanes(LaneConfig(name="default"))}
        save_dev_queue(
            DevQueueStore(tasks=[_cr_liveness_task(address_review_fired_at=None)])
        )
        results = _check_review_recipe_liveness(clients)
        assert all(not r.warn for r in results)

    def test_ticket_level_override_excludes_candidate(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore
        from cw.reconcile.review_recipes import RECIPE_ADDRESS_REVIEW

        _patch_config_enabled(monkeypatch)
        # Lane enables, tier-1 ticket override disables → not a candidate.
        task = _cr_liveness_task(
            address_review_fired_at=None,
            review_recipes={RECIPE_ADDRESS_REVIEW: False},
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_per_recipe_isolation(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore, LaneConfig
        from cw.reconcile.review_recipes import (
            RECIPE_ADDRESS_REVIEW,
            RECIPE_AUTO_FIX_CI,
        )
        from tests.test_pr_hydrate import _pr_state
        from tests.test_reconcile_gate_recipes import _client_with_lanes, _make_task

        _patch_config_enabled(monkeypatch)
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    review_recipes={
                        RECIPE_ADDRESS_REVIEW: True,
                        RECIPE_AUTO_FIX_CI: True,
                    },
                )
            )
        }
        stamp = datetime(2026, 7, 17, 10, 0, tzinfo=UTC)
        address = _cr_liveness_task(
            ticket_id="GEN-AR",
            pr_url="https://github.com/acme/widgets/pull/1",
            address_review_fired_at=None,
        )
        ci = _make_task(
            ticket_id="GEN-CI",
            pr_url="https://github.com/acme/widgets/pull/2",
            pr_state=_pr_state(state="OPEN", attention_state="ci_failing"),
            auto_fix_ci_fired_at=stamp,
        )
        save_dev_queue(DevQueueStore(tasks=[address, ci]))
        results = _check_review_recipe_liveness(clients)
        warned = [r for r in results if r.warn]
        # Only the unfired address_review group warns; the fired auto_fix_ci
        # group does not.
        assert len(warned) == 1
        assert "address_review" in warned[0].name

    def test_dev_queue_load_failure_degrades_gracefully(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_config_enabled(monkeypatch)

        def _boom() -> object:
            msg = "dev queue unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.doctor._deps.load_dev_queue", _boom)
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_orchestrator_config_load_failure_degrades_to_default(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        def _boom() -> object:
            msg = "config unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.doctor.config_checks.load_orchestrator_config", _boom)
        save_dev_queue(DevQueueStore(tasks=[_cr_liveness_task()]))
        # Default OrchestratorConfig has review_recipes_enabled=False → no warn.
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_orchestrator_config_validation_error_degrades_to_default(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The realistic bad-YAML failure mode is ConfigValidationError (a
        CwError), not OSError — load_orchestrator_config raises it directly."""
        from cw.dev_queue import save_dev_queue
        from cw.exceptions import ConfigValidationError
        from cw.models import DevQueueStore

        def _boom() -> object:
            msg = "orchestrator.yaml: bad field"
            raise ConfigValidationError(msg)

        monkeypatch.setattr("cw.doctor.config_checks.load_orchestrator_config", _boom)
        save_dev_queue(DevQueueStore(tasks=[_cr_liveness_task()]))
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)

    def test_dev_queue_validation_error_degrades_gracefully(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The realistic corrupt-dev_queue failure mode is a pydantic
        ValidationError from model_validate, not OSError."""
        from cw.models import DevQueueStore

        _patch_config_enabled(monkeypatch)

        def _boom() -> object:
            # A malformed task dict raises a genuine pydantic ValidationError.
            return DevQueueStore.model_validate({"tasks": ["not-a-task-dict"]})

        monkeypatch.setattr("cw.doctor._deps.load_dev_queue", _boom)
        results = _check_review_recipe_liveness(_liveness_clients())
        assert all(not r.warn for r in results)


class TestCheckAttentionStateCensus:
    """_check_attention_state_census warns on non-draft PRs missing a state."""

    def _candidate(
        self,
        attention_state: str | None,
        *,
        is_draft: bool = False,
        state: str = "OPEN",
        ticket_id: str = "GEN-1",
        pr_num: int = 1,
    ) -> TicketTask:
        from tests.test_pr_hydrate import _pr_state
        from tests.test_reconcile_gate_recipes import _make_task

        return _make_task(
            ticket_id=ticket_id,
            pr_url=f"https://github.com/acme/widgets/pull/{pr_num}",
            pr_state=_pr_state(
                state=state, attention_state=attention_state, is_draft=is_draft
            ),
        )

    def test_no_candidates_no_warn(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[]))
        assert not _check_attention_state_census().warn

    def test_all_hydrated_non_draft_have_state_no_warn(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[self._candidate("changes_requested")]))
        assert not _check_attention_state_census().warn

    def test_non_draft_none_attention_state_warns(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[self._candidate(None)]))
        result = _check_attention_state_census()
        assert result.warn
        assert "GEN-1" in result.detail

    def test_draft_none_attention_state_no_warn(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[self._candidate(None, is_draft=True)]))
        assert not _check_attention_state_census().warn

    def test_un_hydrated_row_excluded_from_census(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore
        from tests.test_reconcile_gate_recipes import _make_task

        task = _make_task(
            pr_url="https://github.com/acme/widgets/pull/1", pr_state=None
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        assert not _check_attention_state_census().warn

    def test_terminal_pr_excluded_by_is_candidate(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[self._candidate(None, state="MERGED")]))
        assert not _check_attention_state_census().warn

    def test_dev_queue_load_failure_degrades_gracefully(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom() -> object:
            msg = "unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.doctor._deps.load_dev_queue", _boom)
        assert not _check_attention_state_census().warn

    def test_dev_queue_validation_error_degrades_gracefully(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The realistic corrupt-dev_queue failure mode is a pydantic
        ValidationError from model_validate, not OSError."""
        from cw.models import DevQueueStore

        def _boom() -> object:
            return DevQueueStore.model_validate({"tasks": ["not-a-task-dict"]})

        monkeypatch.setattr("cw.doctor._deps.load_dev_queue", _boom)
        assert not _check_attention_state_census().warn


class TestRunDoctorReviewRecipeWiring:
    """run_doctor registers both #1201 checks."""

    def test_run_doctor_includes_review_recipe_liveness_and_census_checks(
        self, monkeypatch: pytest.MonkeyPatch, tmp_config_dir: Path
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        report = run_doctor()
        names = [c.name for c in report.checks]
        assert any(n.startswith("review-recipe-liveness") for n in names)
        assert any(n == "attention-state-census" for n in names)


class TestCheckWorkerTmpPressure:
    """#2470: per-client free-inode/space check on the worktree-base mount.

    The conftest autouse ``_mock_disk_usage`` fixture defaults both
    ``cw.doctor.config_checks.check_disk_usage`` and
    ``cw.doctor.config_checks.check_inode_usage`` to a roomy mount; the
    below-threshold cases override those seams explicitly.
    """

    @staticmethod
    def _clients(root: Path) -> dict[str, ClientConfig]:
        from cw.models import ClientConfig

        return {
            "client-a": ClientConfig(
                name="client-a",
                workspace_path=root,
                worktree_base=root / "worktrees",
            )
        }

    def test_healthy_mount_is_ok(self, tmp_path: Path) -> None:
        from cw.doctor.config_checks import _check_worker_tmp_pressure

        results = _check_worker_tmp_pressure(self._clients(tmp_path))

        assert len(results) == 1
        assert results[0].name == "worker-tmp/client-a"
        assert results[0].ok is True
        assert "900,000 free inodes (min 50,000)" in results[0].detail

    def test_low_inodes_fail_naming_client_and_floor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.disk import InodeUsage
        from cw.doctor.config_checks import _check_worker_tmp_pressure

        monkeypatch.setattr(
            "cw.doctor.config_checks.check_inode_usage",
            lambda _path: InodeUsage(total_inodes=1_000_000, free_inodes=10_000),
        )

        (result,) = _check_worker_tmp_pressure(self._clients(tmp_path))

        assert result.ok is False
        assert "'client-a'" in result.detail
        assert "10,000 free inodes, below the 50,000 floor" in result.detail
        assert "max(50,000, 5% of 1,000,000)" in result.detail

    def test_low_space_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.disk import DiskUsage
        from cw.doctor.config_checks import _check_worker_tmp_pressure

        monkeypatch.setattr(
            "cw.doctor.config_checks.check_disk_usage",
            lambda _path: DiskUsage(total_gb=500.0, free_gb=1.5),
        )

        (result,) = _check_worker_tmp_pressure(self._clients(tmp_path))

        assert result.ok is False
        assert "1.5 GB free, below the 5.0 GB floor" in result.detail

    def test_zero_total_inodes_is_ok_and_says_so(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """btrfs reports no fixed inode budget: not a failure."""
        from cw.disk import InodeUsage
        from cw.doctor.config_checks import _check_worker_tmp_pressure

        monkeypatch.setattr(
            "cw.doctor.config_checks.check_inode_usage",
            lambda _path: InodeUsage(total_inodes=0, free_inodes=0),
        )

        (result,) = _check_worker_tmp_pressure(self._clients(tmp_path))

        assert result.ok is True
        assert "inode count not reported" in result.detail

    def test_probe_oserror_fails_with_detail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.disk import InodeUsage
        from cw.doctor.config_checks import _check_worker_tmp_pressure

        probe_error = "statvfs exploded"

        def _raise(_path: Path) -> InodeUsage:
            raise OSError(probe_error)

        monkeypatch.setattr("cw.doctor.config_checks.check_inode_usage", _raise)

        (result,) = _check_worker_tmp_pressure(self._clients(tmp_path))

        assert result.ok is False
        assert probe_error in result.detail

    def test_bad_orchestrator_config_degrades_to_defaults(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.doctor.config_checks import _check_worker_tmp_pressure
        from cw.exceptions import ConfigValidationError

        config_error = "bad orchestrator.yaml"

        def _raise() -> object:
            raise ConfigValidationError(config_error)

        monkeypatch.setattr("cw.doctor._shared.load_orchestrator_config", _raise)

        (result,) = _check_worker_tmp_pressure(self._clients(tmp_path))

        assert result.ok is True
        assert "(min 50,000)" in result.detail

    def test_registered_in_run_doctor(
        self,
        tmp_path: Path,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _stub_claude_version_ok(monkeypatch)
        clients = self._clients(tmp_path)
        monkeypatch.setattr("cw.doctor._deps.load_clients", lambda: clients)

        report = run_doctor()

        assert "worker-tmp/client-a" in {c.name for c in report.checks}

    def test_worker_tmpdir_scope_registered_in_run_doctor(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """run_doctor() includes the #2672 worker-tmpdir-scope check."""
        _stub_claude_version_ok(monkeypatch)
        monkeypatch.setattr(
            "cw.doctor.worker_tmpdir.get_native_daemon_client",
            lambda: mock_native_daemon,
        )

        report = run_doctor()

        by_name = {c.name: c for c in report.checks}
        assert "worker-tmpdir-scope" in by_name
        assert by_name["worker-tmpdir-scope"].ok is True

    def test_spared_unrecorded_workers_registered_in_run_doctor(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """run_doctor() includes the #3257 spared-unrecorded-workers advisory."""
        _stub_claude_version_ok(monkeypatch)
        monkeypatch.setattr(
            "cw.doctor.worker_tmpdir.get_native_daemon_client",
            lambda: mock_native_daemon,
        )
        monkeypatch.setattr(
            "cw.doctor.spared_workers.get_native_daemon_client",
            lambda: mock_native_daemon,
        )

        report = run_doctor()

        by_name = {c.name: c for c in report.checks}
        assert "spared-unrecorded-workers" in by_name
        assert by_name["spared-unrecorded-workers"].ok is True

    def test_worker_tmp_fallback_registered_in_run_doctor(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """run_doctor() includes the #2682 worker-tmp-fallback check."""
        from cw.disk import DiskUsage, InodeUsage

        _stub_claude_version_ok(monkeypatch)
        monkeypatch.setattr(
            "cw.doctor.worker_tmpdir.get_native_daemon_client",
            lambda: mock_native_daemon,
        )
        monkeypatch.setattr(
            "cw.doctor.worker_tmp_fallback.check_disk_usage",
            lambda _path: DiskUsage(total_gb=500.0, free_gb=250.0),
        )
        monkeypatch.setattr(
            "cw.doctor.worker_tmp_fallback.check_inode_usage",
            lambda _path: InodeUsage(total_inodes=1_000_000, free_inodes=900_000),
        )

        report = run_doctor()

        by_name = {c.name: c for c in report.checks}
        assert "worker-tmp-fallback" in by_name
        assert by_name["worker-tmp-fallback"].ok is True


class TestPendingWorktreeOccupiedWedge:
    """``wedge/pending-worktree-occupied`` wiring and reap exclusion (#2516)."""

    _NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)

    def test_collect_wedge_findings_reports_the_class_as_advisory(
        self, tmp_config_dir: Path
    ) -> None:
        from freezegun import freeze_time

        from cw.doctor.core import _collect_wedge_findings
        from cw.doctor.pending_skip_wedge import (
            PENDING_SKIP_WEDGE_THRESHOLD,
            WEDGE_PENDING_WORKTREE_OCCUPIED,
        )
        from cw.models import CwState, DevQueueStore
        from tests._dispatch_tick_helpers import (
            seed_dispatch_events,
            skip_tick_events,
        )

        step = timedelta(seconds=30)
        count = PENDING_SKIP_WEDGE_THRESHOLD
        start = self._NOW - timedelta(seconds=10) - (count - 1) * step
        seed_dispatch_events(
            skip_tick_events(
                "client-a", "TST-P", "worktree_occupied", count=count, start=start
            )
        )
        row = _make_ticket_task(
            ticket_id="TST-P",
            client="client-a",
            created_at=self._NOW - timedelta(days=1),
        )

        with freeze_time(self._NOW):
            findings = _collect_wedge_findings(CwState(), DevQueueStore(tasks=[row]))

        held = [f for f in findings if f.wedge_class == WEDGE_PENDING_WORKTREE_OCCUPIED]
        assert [f.ticket_id for f in held] == ["TST-P"]
        assert DoctorReport(version="x", wedge_findings=held).ok is True

    def test_reap_leaves_a_running_row_of_the_same_ticket_alone(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.config import state_file as _sf
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import _reap_wedge_findings
        from cw.doctor.pending_skip_wedge import WEDGE_PENDING_WORKTREE_OCCUPIED
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        task = TicketTask(
            ticket_id="TST-X",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id=None,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        finding = WedgeFinding(
            wedge_class=WEDGE_PENDING_WORKTREE_OCCUPIED,
            session_id=None,
            ticket_id="TST-X",
            recipe="inspect",
            state_file=str(_sf()),
        )

        assert _reap_wedge_findings([finding]) is None

        store = load_dev_queue()
        (row,) = [t for t in store.tasks if t.ticket_id == "TST-X"]
        assert row.status == QueueItemStatus.RUNNING

    def test_existing_ticket_backed_wedge_class_still_reaps(
        self, tmp_config_dir: Path
    ) -> None:
        """A ticket-backed finding of another class reverts its RUNNING row,
        whether or not a class-12 finding for a different ticket rides along.
        """
        from cw.config import state_file as _sf
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import WedgeFinding, _reap_wedge_findings
        from cw.doctor.pending_skip_wedge import WEDGE_PENDING_WORKTREE_OCCUPIED
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="TST-X",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                    ),
                    TicketTask(
                        ticket_id="TST-Y",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                    ),
                ]
            )
        )
        findings = [
            WedgeFinding(
                wedge_class=WEDGE_PENDING_WORKTREE_OCCUPIED,
                session_id=None,
                ticket_id="TST-Y",
                recipe="inspect",
                state_file=str(_sf()),
                client="client-a",
            ),
            WedgeFinding(
                wedge_class="wedge/task-running-no-session",
                session_id=None,
                ticket_id="TST-X",
                recipe="fix",
                state_file=str(_sf()),
                client="client-a",
            ),
        ]

        assert _reap_wedge_findings(findings) is None

        rows = {t.ticket_id: t.status for t in load_dev_queue().tasks}
        assert rows["TST-X"] == QueueItemStatus.PENDING
        assert rows["TST-Y"] == QueueItemStatus.RUNNING

    def test_reap_scopes_pending_worktree_exclusion_to_client(
        self, tmp_config_dir: Path
    ) -> None:
        """A same-ID row for another client still follows its actionable finding."""
        from cw.config import state_file as _sf
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import WedgeFinding, _reap_wedge_findings
        from cw.doctor.pending_skip_wedge import (
            WEDGE_PENDING_WORKTREE_OCCUPIED,
            PendingWorktreeOccupiedFinding,
        )
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="TST-X",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                    ),
                    TicketTask(
                        ticket_id="TST-X",
                        client="client-b",
                        status=QueueItemStatus.RUNNING,
                    ),
                ]
            )
        )
        findings = [
            PendingWorktreeOccupiedFinding(
                wedge_class=WEDGE_PENDING_WORKTREE_OCCUPIED,
                session_id=None,
                ticket_id="TST-X",
                recipe="inspect",
                state_file=str(_sf()),
                client="client-a",
            ),
            WedgeFinding(
                wedge_class="wedge/task-running-no-session",
                session_id=None,
                ticket_id="TST-X",
                recipe="fix",
                state_file=str(_sf()),
                client="client-b",
            ),
        ]

        assert _reap_wedge_findings(findings) is None

        rows = {(t.client, t.ticket_id): t.status for t in load_dev_queue().tasks}
        assert rows[("client-a", "TST-X")] == QueueItemStatus.RUNNING
        assert rows[("client-b", "TST-X")] == QueueItemStatus.PENDING

    def test_reap_base_pending_worktree_finding_falls_back_to_ticket_scope(
        self, tmp_config_dir: Path
    ) -> None:
        """A base pending finding excludes same-ticket rows across clients."""
        from cw.config import state_file as _sf
        from cw.dev_queue import load_dev_queue, save_dev_queue
        from cw.doctor import WedgeFinding, _reap_wedge_findings
        from cw.doctor.pending_skip_wedge import WEDGE_PENDING_WORKTREE_OCCUPIED
        from cw.models import DevQueueStore, QueueItemStatus, TicketTask

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="TST-X",
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                    ),
                    TicketTask(
                        ticket_id="TST-X",
                        client="client-b",
                        status=QueueItemStatus.RUNNING,
                    ),
                ]
            )
        )
        findings = [
            WedgeFinding(
                wedge_class=WEDGE_PENDING_WORKTREE_OCCUPIED,
                session_id=None,
                ticket_id="TST-X",
                recipe="inspect",
                state_file=str(_sf()),
            ),
            WedgeFinding(
                wedge_class="wedge/task-running-no-session",
                session_id=None,
                ticket_id="TST-X",
                recipe="fix",
                state_file=str(_sf()),
            ),
        ]

        assert _reap_wedge_findings(findings) is None

        rows = {(t.client, t.ticket_id): t.status for t in load_dev_queue().tasks}
        assert rows[("client-a", "TST-X")] == QueueItemStatus.RUNNING
        assert rows[("client-b", "TST-X")] == QueueItemStatus.RUNNING
