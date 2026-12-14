"""Every doctor detector names the owning queue client on its finding (#2928).

``WedgeFinding.client`` defaults to ``None`` so the dataclass stays
constructible, which makes the default itself a silent hole: a new
``WedgeFinding(...)`` call that forgets ``client=`` would fail closed at reap
time (no row is reverted) without any test noticing. Two layers enforce it:

- A static scan of every construction site under ``src/cw/doctor``, bare or
  qualified (``WedgeFinding(...)`` and ``mod.WedgeFinding(...)``). It is the
  only coverage for class 4 (``repo-ahead-of-queue``, needs git and gh) and
  class 9 (the heavier null-liveness seed): both are stated here as covered by
  the scan alone, not claimed as behavioral coverage.
- Behavioral assertions for the cheap-to-seed classes 2, 3, 5, 6, 7, 8 and 13
  (plus the leaked-worker class). Each seeds TWO clients that share one ticket
  number, so a finding that took the wrong client (the other row's, or a
  constant) fails the assertion; a merely missing ``client=`` is not the only
  way to be wrong.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import cw.doctor
from cw.config import load_state, save_state
from cw.dev_queue import load_dev_queue
from cw.dev_queue.dispositions import FINALIZE_GATE_HELD_DISPOSITION
from cw.doctor.wedge import (
    _check_wedge_active_daemon_stale_no_sentinel,
    _check_wedge_active_no_daemon_entry,
    _check_wedge_dead_session_blocked_on_user,
    _check_wedge_leaked_daemon_worker,
    _check_wedge_operator_gated_park,
    _check_wedge_task_running_completed_session,
    _check_wedge_task_running_no_session,
    _check_wedge_terminal_sibling_park,
)
from cw.doctor.wedge._constants import (
    _WEDGE_ACTIVE_DAEMON_STALE_NO_SENTINEL,
    _WEDGE_ACTIVE_NO_DAEMON_ENTRY,
    _WEDGE_BLOCKED_DEAD_SESSION,
    _WEDGE_LEAKED_DAEMON_WORKER,
    _WEDGE_OPERATOR_GATED_PARK,
    _WEDGE_TERMINAL_SIBLING,
)
from cw.models import QueueItemStatus, ReapReason, SessionStatus
from cw.reconcile.leaked_workers import LEAKED_WORKER_GRACE_SECONDS
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._doctor_helpers import stub_daemon_roster
from tests._reconcile_helpers import _stamp_transcript_age
from tests._shared.session_seeding import _make_daemon_session
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    make_blocked,
    make_task,
    seed_queue,
)

if TYPE_CHECKING:
    from cw.doctor._shared import WedgeFinding
    from cw.models import Session, TicketTask

_DOCTOR_ROOT = Path(cw.doctor.__file__).resolve().parent
_FINDING_NAMES = frozenset({"WedgeFinding", "PendingWorktreeOccupiedFinding"})

OTHER = "other"
_CLIENTS = (ACME, OTHER)
_OLD = datetime(2026, 1, 1, tzinfo=UTC)
_STALE_MINUTES = 50  # past the STALE_45M liveness bucket


def _callee_name(func: ast.expr) -> str | None:
    """The constructed name for a bare or qualified call (``mod.Name(...)``)."""
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _construction_sites() -> list[tuple[str, int, bool]]:
    """``(relative path, line, passes client=)`` for every finding construction."""
    sites: list[tuple[str, int, bool]] = []
    for path in sorted(_DOCTOR_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _callee_name(node.func) not in _FINDING_NAMES:
                continue
            has_client = any(kw.arg == "client" for kw in node.keywords)
            rel = path.relative_to(_DOCTOR_ROOT).as_posix()
            sites.append((rel, node.lineno, has_client))
    return sites


def test_every_finding_construction_passes_client() -> None:
    sites = _construction_sites()
    # The scan must actually see the detectors, or a path change would pass vacuously.
    assert len(sites) >= 12, sites
    missing = [f"{rel}:{line}" for rel, line, ok in sites if not ok]
    assert missing == [], f"WedgeFinding construction without client=: {missing}"


def test_the_scan_sees_a_qualified_construction() -> None:
    """``mod.WedgeFinding(...)`` is a construction site, not a blind spot."""
    tree = ast.parse("import x\nx.WedgeFinding(wedge_class='c')\nx.Other()\n")
    names = [_callee_name(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert names == ["WedgeFinding", "Other"]


# ---------------------------------------------------------------------------
# Behavioral: finding.client equals the row's or session's client.
# ---------------------------------------------------------------------------


def _by_client(findings: list[WedgeFinding], wedge_class: str) -> list[str | None]:
    """Sorted ``client`` of every finding of *wedge_class*."""
    return sorted(
        (f.client for f in findings if f.wedge_class == wedge_class),
        key=lambda c: c or "",
    )


def _session_id_clients(
    findings: list[WedgeFinding], wedge_class: str
) -> dict[str | None, str | None]:
    """``{session_id: client}`` for every finding of *wedge_class*."""
    return {f.session_id: f.client for f in findings if f.wedge_class == wedge_class}


def _sid(client: str, tag: str) -> str:
    return f"{tag}-{client}"


def _session(
    client: str,
    session_id: str,
    *,
    status: SessionStatus = SessionStatus.ACTIVE,
    surface_ref: str | None = None,
) -> Session:
    """A daemon ``<client>/auto-dev/ACM-1`` session (same ticket for both clients)."""
    return _make_daemon_session(
        id=session_id,
        client=client,
        name=f"{client}/auto-dev/{ACME_TICKET}",
        surface_ref=surface_ref if surface_ref is not None else f"ref-{session_id}",
        status=status,
        started_at=_OLD,
    )


def _running(client: str, session_id: str | None) -> TicketTask:
    return make_task(
        client=client,
        status=QueueItemStatus.RUNNING,
        session_id=session_id,
        created_at=_OLD,
    )


class TestRunningTaskClasses:
    """Classes 2 and 3 read the queue row's client."""

    def test_class_2_session_id_none_branch(self, tmp_config_dir: Path) -> None:
        """RUNNING, no session_id, past SPAWN_GRACE_SECONDS: the row's client."""
        seed_queue([_running(client, None) for client in _CLIENTS])

        findings = _check_wedge_task_running_no_session(load_state(), load_dev_queue())

        assert _by_client(findings, "wedge/task-running-no-session") == [
            ACME,
            OTHER,
        ]

    def test_class_2_session_not_live_branch(self, tmp_config_dir: Path) -> None:
        """RUNNING, session_id not among the live sessions: the row's client."""
        tasks = [_running(c, _sid(c, "gone")) for c in _CLIENTS]
        seed_queue(tasks)

        findings = _check_wedge_task_running_no_session(load_state(), load_dev_queue())

        assert _session_id_clients(findings, "wedge/task-running-no-session") == {
            _sid(ACME, "gone"): ACME,
            _sid(OTHER, "gone"): OTHER,
        }

    def test_class_2_names_the_row_not_the_session(self, tmp_config_dir: Path) -> None:
        """A row bound to a TIMED_OUT session of ANOTHER client keeps its own client.

        The session record is deliberately foreign: the finding follows the
        queue row, which is what the reap reverts.
        """
        row = _running(ACME, "shared")
        foreign = _session(OTHER, "shared", status=SessionStatus.TIMED_OUT)
        seed_queue([row], [foreign])

        findings = _check_wedge_task_running_no_session(load_state(), load_dev_queue())

        assert [(f.session_id, f.client) for f in findings] == [("shared", ACME)]

    def test_class_3(self, tmp_config_dir: Path) -> None:
        """RUNNING row bound to a COMPLETED session: the row's client."""
        tasks = [_running(c, _sid(c, "done")) for c in _CLIENTS]
        sessions = [
            _session(c, _sid(c, "done"), status=SessionStatus.COMPLETED)
            for c in _CLIENTS
        ]
        seed_queue(tasks, sessions)

        findings = _check_wedge_task_running_completed_session(
            load_state(), load_dev_queue()
        )

        assert _session_id_clients(
            findings, "wedge/task-running-completed-session"
        ) == {_sid(ACME, "done"): ACME, _sid(OTHER, "done"): OTHER}


class TestBlockedOnUserClasses:
    """Classes 5, 7 and 13 read the BLOCKED_ON_USER row's client."""

    def test_class_5_dead_session_blocked(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_daemon_roster(tmp_path, monkeypatch)
        tasks = [make_blocked(client=c, session_id=_sid(c, "dead")) for c in _CLIENTS]
        seed_queue(tasks)

        findings = _check_wedge_dead_session_blocked_on_user(
            load_state(), load_dev_queue()
        )

        assert _session_id_clients(findings, _WEDGE_BLOCKED_DEAD_SESSION) == {
            _sid(ACME, "dead"): ACME,
            _sid(OTHER, "dead"): OTHER,
        }

    def test_class_7_terminal_sibling_park(self, tmp_config_dir: Path) -> None:
        tasks = [
            make_blocked(
                client=c,
                session_id=None,
                attempts=0,
                disposition=ReapReason.TERMINAL_SIBLING.value,
            )
            for c in _CLIENTS
        ]
        seed_queue(tasks)

        findings = _check_wedge_terminal_sibling_park(load_dev_queue())

        assert _by_client(findings, _WEDGE_TERMINAL_SIBLING) == [ACME, OTHER]

    def test_class_13_operator_gated_park(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_daemon_roster(tmp_path, monkeypatch)
        # A session id absent from state is unsettled, so the park holds a lane
        # slot and class 13 reports it (#3774).
        tasks = [
            make_blocked(
                client=c,
                session_id=_sid(c, "gated"),
                disposition=FINALIZE_GATE_HELD_DISPOSITION,
            )
            for c in _CLIENTS
        ]
        seed_queue(tasks)

        findings = _check_wedge_operator_gated_park(load_state(), load_dev_queue())

        assert _session_id_clients(findings, _WEDGE_OPERATOR_GATED_PARK) == {
            _sid(ACME, "gated"): ACME,
            _sid(OTHER, "gated"): OTHER,
        }


class TestSessionClasses:
    """Classes 6, 8 and the leaked worker read the cw session's client."""

    def test_class_6_active_no_daemon_entry(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_daemon_roster(tmp_path, monkeypatch)
        seed_queue([], [_session(c, _sid(c, "phantom")) for c in _CLIENTS])

        findings = _check_wedge_active_no_daemon_entry(load_state())

        assert _session_id_clients(findings, _WEDGE_ACTIVE_NO_DAEMON_ENTRY) == {
            _sid(ACME, "phantom"): ACME,
            _sid(OTHER, "phantom"): OTHER,
        }

    def test_class_8_active_daemon_stale_no_sentinel(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        daemon = stub_daemon_roster(tmp_path, monkeypatch)
        sessions = []
        for client in _CLIENTS:
            worktree = tmp_path / f"wt-{client}"
            ref = daemon.seed_live_worker(worktree)
            _stamp_transcript_age(
                Path.home(), worktree, stale_minutes=_STALE_MINUTES, surface_ref=ref
            )
            session = _session(client, _sid(client, "stale"), surface_ref=ref)
            session.worktree_path = worktree
            sessions.append(session)
        seed_queue([], sessions)

        findings = _check_wedge_active_daemon_stale_no_sentinel(
            load_state(), load_dev_queue()
        )

        assert _session_id_clients(
            findings, _WEDGE_ACTIVE_DAEMON_STALE_NO_SENTINEL
        ) == {
            _sid(ACME, "stale"): ACME,
            _sid(OTHER, "stale"): OTHER,
        }

    def test_class_8_skips_a_registered_orchestrator(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A quiet orchestrator is idle by design, so --reap must not complete it."""
        daemon = stub_daemon_roster(tmp_path, monkeypatch)
        worktree = tmp_path / "wt-orchestrator"
        ref = daemon.seed_live_worker(worktree)
        _stamp_transcript_age(
            Path.home(), worktree, stale_minutes=_STALE_MINUTES, surface_ref=ref
        )
        session = _session(ACME, _sid(ACME, "orch"), surface_ref=ref)
        session.worktree_path = worktree
        control = _check_wedge_active_daemon_stale_no_sentinel
        seed_queue([], [session])
        assert control(load_state(), load_dev_queue())

        state = load_state()
        state.sessions[0].is_orchestrator = True
        save_state(state)

        assert control(load_state(), load_dev_queue()) == []

    def test_leaked_worker_with_a_session_names_the_session_client(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        daemon = stub_daemon_roster(tmp_path, monkeypatch)
        sessions = [
            _session(
                c,
                _sid(c, "leak"),
                status=SessionStatus.COMPLETED,
                surface_ref=daemon.seed_live_worker(tmp_path / f"leak-{c}"),
            )
            for c in _CLIENTS
        ]
        seed_queue([], sessions)

        findings = _check_wedge_leaked_daemon_worker(load_state())

        assert _session_id_clients(findings, _WEDGE_LEAKED_DAEMON_WORKER) == {
            _sid(ACME, "leak"): ACME,
            _sid(OTHER, "leak"): OTHER,
        }

    def test_leaked_worker_with_no_session_has_no_client(
        self, tmp_path: Path, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The one allow-listed ``client=None``: no cw session owns the worker."""
        write_clients_yaml(
            ClientSpec(ACME, workspace_path=tmp_path / "ws", worktree_base=tmp_path)
        )
        daemon = stub_daemon_roster(tmp_path, monkeypatch)
        aged = datetime.now(UTC) - timedelta(seconds=10 * LEAKED_WORKER_GRACE_SECONDS)
        short_id = daemon.seed_live_worker(
            tmp_path / "orphan-wt", started_at_ms=int(aged.timestamp() * 1000)
        )
        seed_queue([])

        findings = _check_wedge_leaked_daemon_worker(load_state())

        assert [(f.session_id, f.client, f.daemon_short_id) for f in findings] == [
            (None, None, short_id)
        ]
