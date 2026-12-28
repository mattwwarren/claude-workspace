"""Tests for cw.dev_queue and related CLI commands."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, TypedDict, cast

import pytest
from click.testing import CliRunner
from freezegun import freeze_time
from pydantic import ValidationError

from cw.atomic import _BACKUP_SUFFIX
from cw.cli import main
from cw.config import get_client, load_clients, load_orchestrator_config
from cw.dev_queue import (
    DEFAULT_PRUNE_OLDER_THAN_DAYS,
    STAGE_STOP_HELD_DISPOSITION,
    _find_ticket,
    _lock,
    add_ticket,
    cancel_task_for_session,
    cancel_ticket,
    clear_tickets,
    list_tickets,
    load_dev_queue,
    load_plan,
    migrate_dev_queue,
    plan_path,
    prune_tickets,
    register_watched_pr,
    remove_ticket,
    requeue_ticket,
    resolve_client,
    save_dev_queue,
    save_plan,
    select_clearable_tickets,
    select_prunable_tickets,
    transition_task_status,
    wait_for_terminal,
)
from cw.dev_queue.crud import (
    StrictAddResult,
    add_ticket_if_absent,
    build_queued_task,
    register_or_adopt_watched_pr,
)
from cw.dev_queue.lifecycle import _advance_task_pointer, _stage_regress
from cw.dispatch import (
    FRESHNESS_MAIN_BEHIND,
    FRESHNESS_MAIN_DETACHED,
    FRESHNESS_MAIN_DIRTY_CHECKOUT,
    FRESHNESS_MAIN_DIVERGED,
    FRESHNESS_NON_MAIN_HEAD,
    _lane_stats_for_client,
)
from cw.dispatch.claim.screening import resolve_occupied_ticket_ids
from cw.exceptions import (
    ApproveGateError,
    CwError,
    LaneNotFoundError,
    UnknownClientError,
)
from cw.models import (
    DEFAULT_LANE,
    DEFAULT_STAGE,
    DEV_QUEUE_SCHEMA_VERSION,
    OCCUPIED_LANE_STATUSES,
    ClientConfig,
    DevQueueStore,
    DispatchPlan,
    DispatchSkipReason,
    LaneConfig,
    LaunchedFixWorker,
    MustFixOverride,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
    TicketTask,
    UsageLimitAct,
    WatchedPr,
)
from cw.models.gate_release import GateRelease
from cw.models.pr_ref import PrRef
from cw.plan_fingerprint import compute_body_sha
from cw.reconcile.liveness_page import close_command
from cw.worktree import is_genuinely_live_home_reason, worktree_path_for
from tests._adopt_pr_helpers import make_repair_feedback
from tests._cli_review_helpers import _enter_operator_machine
from tests._clients_yaml import ClientSpec, pipeline_stages_extra, write_clients_yaml
from tests._reconcile_helpers import (
    _routed_last_result,
    _write_agent_spawn_stamp,
    gate_blocked_last_result,
    park_via_routing,
)
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._shared.daemon_fakes import (
    _stop_leaves_worker_listed,
    _stop_makes_roster_unreadable,
)
from tests._shared.default_paths import default_path
from tests._shared.lock_helpers import _seed_lock_holds
from tests._shared.review_builders import plan_body, stub_fetch_plan
from tests._shared.scope_grant_builders import make_grant
from tests._shared.scope_park_builders import (
    RECOVERY_ONLY_FIELDS,
    make_recovered_task,
)
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _patch_ticks,
)
from tests._shared.stage_stop_builders import no_stop_client
from tests._ticket_view_helpers import (
    CASES,
    bound_session_for,
    install_acme_client,
    make_blocked,
    make_constraints,
    make_override,
    make_resolutions,
    make_task,
    seed_queue,
    write_lane_client,
)
from tests._worktree_helpers import patch_worktree

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from click.testing import Result

    from cw.models import ReapReason, Session
    from cw.models.review_feedback import ReviewFeedback
    from cw.models.scope_grant import ScopeGrant
    from cw.native_daemon import FakeNativeDaemonClient
    from cw.review_adjudication import AdjudicationOutcome
    from cw.review_convergence import ConvergenceLedger
    from cw.review_findings import ReviewVerdict
    from tests._shared.daemon_fakes import CapturedEvent


class _ScopeDriftSeed(TypedDict, total=False):
    """The parked-row facts a refusal case overrides."""

    stage: Stage
    blocked_reason: str
    status: QueueItemStatus


class _FindingExtra(TypedDict, total=False):
    """The adjudication an operator-action finding carries."""

    outcome: AdjudicationOutcome
    rationale: str


class _TerminalOptIns(TypedDict, total=False):
    """The flags that opt a terminal row into a requeue."""

    from_cancelled: bool
    from_failed: bool
    from_completed: bool


class _RestageFlags(TypedDict):
    """The flags that let a PENDING row be restaged in place."""

    idempotent_pending: bool
    infer_regress: bool


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_dev_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect dev queue file and lock to tmp_path.

    Also writes a minimal clients.yaml so add_ticket's lane validation can
    resolve 'genhealth' and 'other' (the client names used across these tests).
    Both clients have no explicit lanes, so effective_lanes synthesises the
    default 'default' lane, which is what every TicketTask defaults to.
    """
    dev_queue_file = tmp_path / "dev_queue.json"
    dev_queue_lock = tmp_path / ".dev_queue.lock"
    dev_plan_file = tmp_path / "dev_plan.json"
    dev_plan_lock = tmp_path / ".dev_plan.lock"

    monkeypatch.setattr("cw.config.DEV_QUEUE_FILE", dev_queue_file)
    monkeypatch.setattr("cw.config.DEV_QUEUE_LOCK", dev_queue_lock)
    monkeypatch.setattr("cw.config.DEV_PLAN_FILE", dev_plan_file)
    monkeypatch.setattr("cw.config.DEV_PLAN_LOCK", dev_plan_lock)

    ws = tmp_path / "ws"
    write_clients_yaml(
        ClientSpec("genhealth", ws), ClientSpec("other", ws), ensure_workspaces=True
    )

    return tmp_path


@pytest.fixture
def tmp_orchestrator_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect orchestrator config file to tmp_path."""
    config_dir = tmp_path / ".claude-workspace"
    config_file = config_dir / "orchestrator.yaml"

    monkeypatch.setattr("cw.config.ORCHESTRATOR_CONFIG_DIR", config_dir)
    monkeypatch.setattr("cw.config.ORCHESTRATOR_CONFIG_FILE", config_file)

    return tmp_path


@pytest.fixture
def sample_config() -> OrchestratorConfig:
    """OrchestratorConfig with a GEN -> genhealth prefix mapping."""
    return OrchestratorConfig(
        tick_interval_seconds=30,
        per_client_max_parallel={"default": 2},
        linear_prefix_map={"GEN": "genhealth"},
    )


# ---------------------------------------------------------------------------
# TestResolveClient
# ---------------------------------------------------------------------------


class TestResolveClient:
    def test_client_override_wins(self, sample_config: OrchestratorConfig) -> None:
        result = resolve_client("GEN-100", sample_config, client_override="myteam")
        assert result == "myteam"

    def test_prefix_map_resolves_client(
        self, sample_config: OrchestratorConfig
    ) -> None:
        result = resolve_client("GEN-100", sample_config, client_override=None)
        assert result == "genhealth"

    def test_prefix_map_resolves_any_suffix(
        self, sample_config: OrchestratorConfig
    ) -> None:
        result = resolve_client("GEN-999", sample_config, client_override=None)
        assert result == "genhealth"

    def test_unknown_prefix_raises_cw_error(
        self, sample_config: OrchestratorConfig
    ) -> None:
        with pytest.raises(CwError, match="Cannot resolve client"):
            resolve_client("ABC-5", sample_config, client_override=None)

    def test_no_dash_in_ticket_raises_cw_error(
        self, sample_config: OrchestratorConfig
    ) -> None:
        with pytest.raises(CwError, match="Cannot resolve client"):
            resolve_client("NODASH", sample_config, client_override=None)

    def test_client_override_takes_precedence_over_missing_prefix(
        self, sample_config: OrchestratorConfig
    ) -> None:
        result = resolve_client("UNKNOWN-1", sample_config, client_override="override")
        assert result == "override"


# ---------------------------------------------------------------------------
# TestLoadSaveDevQueue
# ---------------------------------------------------------------------------


class TestLoadSaveDevQueue:
    def test_load_missing_file_returns_empty_store(self, tmp_dev_queue: Path) -> None:
        store = load_dev_queue()
        assert store.tasks == []

    def test_add_ticket_persists_to_store(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="GEN-100", client="genhealth")
        add_ticket(task)
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].ticket_id == "GEN-100"
        assert store.tasks[0].client == "genhealth"

    def test_add_multiple_tickets(self, tmp_dev_queue: Path) -> None:
        add_ticket(TicketTask(ticket_id="GEN-100", client="genhealth"))
        add_ticket(TicketTask(ticket_id="GEN-101", client="genhealth"))
        store = load_dev_queue()
        assert len(store.tasks) == 2
        ids = [t.ticket_id for t in store.tasks]
        assert "GEN-100" in ids
        assert "GEN-101" in ids

    def test_ticket_default_status_is_pending(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="GEN-200", client="genhealth")
        add_ticket(task)
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.PENDING

    def test_ticket_priority_stored(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="GEN-300", client="genhealth", priority=5)
        add_ticket(task)
        store = load_dev_queue()
        assert store.tasks[0].priority == 5

    # -- #1653: a parked row owns the ticket; re-adding is refused ---------

    def test_add_refused_when_row_parked_blocked_on_user(
        self, tmp_dev_queue: Path
    ) -> None:
        """A BLOCKED_ON_USER row blocks a re-add — no sibling row is minted."""
        parked = TicketTask(
            ticket_id="GEN-400",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="ambiguities_pending_resolution",
        )
        save_dev_queue(DevQueueStore(tasks=[parked]))

        inserted = add_ticket(TicketTask(ticket_id="GEN-400", client="genhealth"))

        assert inserted is False
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def test_add_refused_when_row_awaiting_operator_signoff(
        self, tmp_dev_queue: Path
    ) -> None:
        """An AWAITING_OPERATOR_SIGNOFF row blocks a re-add too."""
        parked = TicketTask(
            ticket_id="GEN-401",
            client="genhealth",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[parked]))

        inserted = add_ticket(TicketTask(ticket_id="GEN-401", client="genhealth"))

        assert inserted is False
        assert len(load_dev_queue().tasks) == 1

    def test_add_parked_refusal_is_not_stage_scoped(self, tmp_dev_queue: Path) -> None:
        """Unlike the terminal dedup, a park blocks adds at ANY stage."""
        parked = TicketTask(
            ticket_id="GEN-402",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="plan_pending_approval",
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[parked]))

        inserted = add_ticket(
            TicketTask(ticket_id="GEN-402", client="genhealth", stage=Stage.IMPL)
        )

        assert inserted is False
        assert len(load_dev_queue().tasks) == 1

    def test_add_parked_other_ticket_still_inserts(self, tmp_dev_queue: Path) -> None:
        """A park on one ticket never blocks enqueueing a different ticket."""
        parked = TicketTask(
            ticket_id="GEN-403",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="review_pending_approval",
        )
        save_dev_queue(DevQueueStore(tasks=[parked]))

        inserted = add_ticket(TicketTask(ticket_id="GEN-404", client="genhealth"))

        assert inserted is True
        assert len(load_dev_queue().tasks) == 2

    def test_save_dev_queue_first_write_creates_no_backup(
        self, tmp_dev_queue: Path
    ) -> None:
        save_dev_queue(DevQueueStore())
        assert list(tmp_dev_queue.glob(f"dev_queue.json{_BACKUP_SUFFIX}*")) == []

    def test_save_dev_queue_rotates_backup_on_second_write(
        self, tmp_dev_queue: Path
    ) -> None:
        first = DevQueueStore(
            tasks=[TicketTask(ticket_id="GEN-100", client="genhealth")]
        )
        save_dev_queue(first)
        first_payload = (tmp_dev_queue / "dev_queue.json").read_text(encoding="utf-8")

        second = DevQueueStore(
            tasks=[TicketTask(ticket_id="GEN-200", client="genhealth")]
        )
        save_dev_queue(second)

        backups = list(tmp_dev_queue.glob(f"dev_queue.json{_BACKUP_SUFFIX}*"))
        assert len(backups) == 1
        assert backups[0].read_text(encoding="utf-8") == first_payload

    def test_save_dev_queue_backup_rotation_keeps_last_five(
        self, tmp_dev_queue: Path
    ) -> None:
        for i in range(7):
            store = DevQueueStore(
                tasks=[TicketTask(ticket_id=f"GEN-{i}", client="genhealth")]
            )
            save_dev_queue(store)

        backups = list(tmp_dev_queue.glob(f"dev_queue.json{_BACKUP_SUFFIX}*"))
        assert len(backups) == 5

    def test_save_dev_queue_refuses_real_path(
        self,
        tmp_dev_queue: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """save_dev_queue must refuse to write under the real state dir (#1017)."""
        from unittest.mock import MagicMock

        import cw.config

        real_dev_queue_file = cw.config._REAL_STATE_DIR / "dev_queue.json"
        monkeypatch.setattr("cw.config.DEV_QUEUE_FILE", real_dev_queue_file)
        mock_write = MagicMock()
        mock_rotate = MagicMock()
        monkeypatch.setattr("cw.dev_queue.storage.atomic_write_text", mock_write)
        monkeypatch.setattr("cw.dev_queue.storage.rotate_backup", mock_rotate)

        with pytest.raises(CwError, match="refusing real-state write"):
            save_dev_queue(DevQueueStore())

        mock_write.assert_not_called()
        mock_rotate.assert_not_called()


# ---------------------------------------------------------------------------
# TestListTickets
# ---------------------------------------------------------------------------


class TestListTickets:
    def test_list_all_tickets(self, tmp_dev_queue: Path) -> None:
        add_ticket(TicketTask(ticket_id="GEN-100", client="genhealth"))
        add_ticket(TicketTask(ticket_id="ABC-1", client="other"))
        tickets = list_tickets()
        assert len(tickets) == 2

    def test_list_filtered_by_client(self, tmp_dev_queue: Path) -> None:
        add_ticket(TicketTask(ticket_id="GEN-100", client="genhealth"))
        add_ticket(TicketTask(ticket_id="ABC-1", client="other"))
        tickets = list_tickets(client="genhealth")
        assert len(tickets) == 1
        assert tickets[0].ticket_id == "GEN-100"

    def test_list_empty_returns_empty(self, tmp_dev_queue: Path) -> None:
        tickets = list_tickets()
        assert tickets == []


# ---------------------------------------------------------------------------
# TestConcurrentAdd
# ---------------------------------------------------------------------------


class TestConcurrentAdd:
    def test_concurrent_adds_do_not_lose_data(self, tmp_dev_queue: Path) -> None:
        """File locking prevents concurrent adds from losing data."""
        n = 20
        errors: list[Exception] = []

        def _add(i: int) -> None:
            try:
                add_ticket(TicketTask(ticket_id=f"GEN-{i}", client="genhealth"))
            except Exception as e:  # noqa: BLE001
                # Sanctioned broad-catch per PYTHON-PATTERNS.md:316-331
                # (3-part justification — paired-test part is N/A because
                # the catch IS the test scaffold collecting per-thread
                # failures for the assertion on line 210):
                # 1. Test-scaffold surface: the assertion under test
                #    (errors == []) needs to surface ANY thread-local
                #    exception, including unexpected ones — narrowing
                #    here would mask real bugs.
                # 2. Logging: caught exception is appended to the
                #    'errors' list and surfaced in the assertion message
                #    on failure.
                # 3. Non-critical: this is a test thread; the main
                #    test orchestrates failure surfacing via the errors
                #    list and asserts on it after join().
                errors.append(e)

        threads = [threading.Thread(target=_add, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Errors during concurrent adds: {errors}"
        store = load_dev_queue()
        assert len(store.tasks) == n


# ---------------------------------------------------------------------------
# TestDevQueueStoreModel
# ---------------------------------------------------------------------------


class TestDevQueueStoreModel:
    def test_pending_filters_correctly(self) -> None:
        store = DevQueueStore(
            tasks=[
                TicketTask(ticket_id="A", client="c", status=QueueItemStatus.PENDING),
                TicketTask(ticket_id="B", client="c", status=QueueItemStatus.RUNNING),
                TicketTask(ticket_id="C", client="c", status=QueueItemStatus.COMPLETED),
            ]
        )
        assert len(store.pending()) == 1
        assert store.pending()[0].ticket_id == "A"

    def test_running_filters_correctly(self) -> None:
        store = DevQueueStore(
            tasks=[
                TicketTask(ticket_id="A", client="c", status=QueueItemStatus.PENDING),
                TicketTask(ticket_id="B", client="c", status=QueueItemStatus.RUNNING),
            ]
        )
        assert len(store.running()) == 1
        assert store.running()[0].ticket_id == "B"

    def test_by_client_filters_correctly(self) -> None:
        store = DevQueueStore(
            tasks=[
                TicketTask(ticket_id="A", client="alpha"),
                TicketTask(ticket_id="B", client="beta"),
                TicketTask(ticket_id="C", client="alpha"),
            ]
        )
        assert len(store.by_client("alpha")) == 2
        assert len(store.by_client("beta")) == 1
        assert store.by_client("gamma") == []


# ---------------------------------------------------------------------------
# TestOrchestratorConfig
# ---------------------------------------------------------------------------


class TestOrchestratorConfig:
    def test_creates_default_file_when_missing(
        self, tmp_orchestrator_config: Path
    ) -> None:
        config = load_orchestrator_config()
        config_file = (
            tmp_orchestrator_config / ".claude-workspace" / "orchestrator.yaml"
        )
        assert config_file.exists()
        assert config.tick_interval_seconds == 30

    def test_loads_existing_file(self, tmp_orchestrator_config: Path) -> None:
        config_dir = tmp_orchestrator_config / ".claude-workspace"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "orchestrator.yaml"
        config_file.write_text(
            "tick_interval_seconds: 60\n"
            "per_client_max_parallel:\n"
            "  genhealth: 3\n"
            "linear_prefix_map:\n"
            "  GEN: genhealth\n"
        )
        config = load_orchestrator_config()
        assert config.tick_interval_seconds == 60
        assert config.per_client_max_parallel == {"genhealth": 3}
        assert config.linear_prefix_map == {"GEN": "genhealth"}

    def test_default_values(self) -> None:
        config = OrchestratorConfig()
        assert config.tick_interval_seconds == 30
        assert config.per_client_max_parallel == {}
        assert config.linear_prefix_map == {}


# ---------------------------------------------------------------------------
# TestCLIDevQueueAdd
# ---------------------------------------------------------------------------


class TestCLIDevQueueAdd:
    def test_add_with_client_flag(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Patch events.record_event to no-op
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "ABC-5", "--client", "genhealth"]
        )
        assert result.exit_code == 0, result.output
        assert "ABC-5" in result.output
        assert "genhealth" in result.output
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].ticket_id == "ABC-5"
        assert store.tasks[0].client == "genhealth"

    def test_add_resolves_via_prefix_map(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_dir = tmp_orchestrator_config / ".claude-workspace"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "orchestrator.yaml"
        config_file.write_text(
            "tick_interval_seconds: 30\n"
            "per_client_max_parallel: {}\n"
            "linear_prefix_map:\n"
            "  GEN: genhealth\n"
        )
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "add", "GEN-100"])
        assert result.exit_code == 0, result.output
        assert "genhealth" in result.output
        store = load_dev_queue()
        assert store.tasks[0].client == "genhealth"

    def test_add_multiple_tickets(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config_dir = tmp_orchestrator_config / ".claude-workspace"
        config_dir.mkdir(parents=True)
        config_file = config_dir / "orchestrator.yaml"
        config_file.write_text(
            "tick_interval_seconds: 30\n"
            "per_client_max_parallel: {}\n"
            "linear_prefix_map:\n"
            "  GEN: genhealth\n"
        )
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "add", "GEN-100", "GEN-101"])
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert len(store.tasks) == 2

    def test_add_unknown_prefix_fails(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "add", "UNKNOWN-1"])
        assert result.exit_code != 0
        assert "Cannot resolve client" in result.output

    def test_add_with_priority(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "ABC-5", "--client", "genhealth", "--priority", "3"],
        )
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert store.tasks[0].priority == 3

    def test_add_undeclared_lane_exits_nonzero(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """cw dev-queue add with undeclared --lane exits non-zero."""
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "ABC-5", "--client", "genhealth", "--lane", "fast"],
        )
        assert result.exit_code != 0
        assert "fast" in result.output

    def test_add_with_stage_impl_lands_task_at_impl(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """cw dev-queue add --stage impl lands the task at IMPL (GitHub #1682)."""
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "ABC-5", "--client", "genhealth", "--stage", "impl"],
        )
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.IMPL
        assert store.tasks[0].stage_high_water == Stage.IMPL

    def test_add_without_stage_defaults_to_plan(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression guard: omitting --stage keeps today's default behavior."""
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "ABC-5", "--client", "genhealth"]
        )
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.PLAN
        assert store.tasks[0].stage_high_water is None

    def test_add_with_invalid_stage_choice_exits_nonzero_and_does_not_insert(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unrecognized --stage value fails loudly at parse time (no fallback)."""
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "ABC-5", "--client", "genhealth", "--stage", "bogus"],
        )
        assert result.exit_code != 0
        output_lower = result.output.lower()
        assert "invalid choice" in output_lower or "error" in output_lower
        store = load_dev_queue()
        assert store.tasks == []

    def test_add_with_stage_not_in_client_pipeline_exits_nonzero(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--stage review against a pipeline that excludes review exits non-zero."""
        ws = tmp_dev_queue / "ws"
        write_clients_yaml(
            ClientSpec("genhealth", ws, extra=pipeline_stages_extra("plan", "impl"))
        )
        monkeypatch.setattr("cw.cli.dev_queue.crud.record_event", lambda *_, **__: None)
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "add",
                "ABC-5",
                "--client",
                "genhealth",
                "--stage",
                "review",
            ],
        )
        assert result.exit_code != 0
        assert "not in the pipeline" in result.output

    def test_add_with_stage_emits_ticket_enqueued_event_with_stage_field(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The TICKET_ENQUEUED payload carries the resolved stage (GitHub #1682)."""
        events: list[tuple[OrchestratorEventType, dict[str, object], str | None]] = []
        monkeypatch.setattr(
            "cw.dev_queue.crud.record_event",
            lambda etype, payload=None, **kw: events.append(
                (etype, payload or {}, kw.get("correlation_id"))
            ),
        )
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "add", "ABC-5", "--client", "genhealth", "--stage", "impl"],
        )
        assert result.exit_code == 0, result.output
        enqueued = [e for e in events if e[0] == OrchestratorEventType.TICKET_ENQUEUED]
        assert len(enqueued) == 1
        _, payload, _ = enqueued[0]
        assert payload["stage"] == "impl"

    def test_add_without_stage_emits_ticket_enqueued_event_with_plan_stage(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression guard: the payload's existing keys plus a default 'plan'."""
        events: list[tuple[OrchestratorEventType, dict[str, object], str | None]] = []
        monkeypatch.setattr(
            "cw.dev_queue.crud.record_event",
            lambda etype, payload=None, **kw: events.append(
                (etype, payload or {}, kw.get("correlation_id"))
            ),
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "add", "ABC-5", "--client", "genhealth"]
        )
        assert result.exit_code == 0, result.output
        enqueued = [e for e in events if e[0] == OrchestratorEventType.TICKET_ENQUEUED]
        assert len(enqueued) == 1
        _, payload, _ = enqueued[0]
        assert payload["stage"] == "plan"
        assert payload["ticket_id"] == "ABC-5"
        assert payload["client"] == "genhealth"


# ---------------------------------------------------------------------------
# TestCLIDevQueueStatus
# ---------------------------------------------------------------------------


class TestCLIDevQueueStatus:
    def test_status_empty_queue(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
    ) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "empty" in result.output.lower()

    def test_status_renders_table(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
    ) -> None:
        add_ticket(TicketTask(ticket_id="GEN-100", client="genhealth"))
        add_ticket(TicketTask(ticket_id="GEN-101", client="genhealth"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "genhealth" in result.output
        assert "GEN-100" in result.output
        assert "GEN-101" in result.output

    def test_status_shows_counts(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
    ) -> None:
        add_ticket(TicketTask(ticket_id="GEN-100", client="genhealth"))
        add_ticket(TicketTask(ticket_id="GEN-101", client="genhealth"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        # 2 pending tickets
        assert "2" in result.output

    def test_status_filtered_by_client(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
    ) -> None:
        add_ticket(TicketTask(ticket_id="GEN-100", client="genhealth"))
        add_ticket(TicketTask(ticket_id="ABC-1", client="other"))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status", "--client", "genhealth"])
        assert result.exit_code == 0, result.output
        assert "genhealth" in result.output
        assert "other" not in result.output

    def test_status_stale_tick_shows_marker(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stale tick_at → [STALE — no tick in Ns] appended to the tick line."""
        from datetime import timedelta

        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-200", client="genhealth"))
        stale_at = datetime.now(UTC) - timedelta(seconds=150)
        tick = TickSummary(
            claimed=0, pending=1, running=0, cap=3, skip_reason="none", tick_at=stale_at
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"genhealth": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[STALE — no tick in " in result.output

    def test_status_fresh_tick_no_marker(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fresh tick_at → no [STALE] marker."""
        from datetime import timedelta

        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-201", client="genhealth"))
        fresh_at = datetime.now(UTC) - timedelta(seconds=10)
        tick = TickSummary(
            claimed=0, pending=1, running=0, cap=3, skip_reason="none", tick_at=fresh_at
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"genhealth": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "[STALE" not in result.output

    def test_status_shows_longest_completed_lock_hold(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
    ) -> None:
        """Seeded lock-hold records render one footer line (#2637)."""
        add_ticket(TicketTask(ticket_id="GEN-300", client="genhealth"))
        _seed_lock_holds(
            {
                "at": datetime.now(UTC) - timedelta(minutes=14),
                "held_s": 12.4,
                "caller": "cw.dispatch.tick:dispatch_tick",
            }
        )

        result = CliRunner().invoke(main, ["dev-queue", "status"])

        assert result.exit_code == 0, result.output
        assert "Longest completed lock hold, last hour:" in result.output
        assert "sessions 12.4s (cw.dispatch.tick:dispatch_tick, 14m ago" in (
            result.output
        )

    def test_status_without_lock_holds_has_no_footer(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
    ) -> None:
        add_ticket(TicketTask(ticket_id="GEN-301", client="genhealth"))

        result = CliRunner().invoke(main, ["dev-queue", "status"])

        assert result.exit_code == 0, result.output
        assert "Longest completed lock hold" not in result.output

    def test_status_footer_absent_when_host_clock_stalls(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        stalled_host_clock: None,
    ) -> None:
        """A slow host must not write its own lock holds into the footer (#3833)."""
        from cw._lock_hold import read_window
        from cw.config import state_dir

        add_ticket(TicketTask(ticket_id="GEN-304", client="genhealth"))

        result = CliRunner().invoke(main, ["dev-queue", "status"])

        assert result.exit_code == 0, result.output
        assert "Longest completed lock hold" not in result.output
        assert read_window(state_dir(), now=datetime.now(UTC)).records == []

    def test_status_json_unchanged_by_lock_holds(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json stays a dict keyed by client; lock holds live in doctor --json."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-302", client="genhealth"))
        _seed_lock_holds({"held_s": 12.0})
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason="none",
            tick_at=datetime.now(UTC),
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"genhealth": tick},
        )

        result = CliRunner().invoke(main, ["dev-queue", "status", "--json"])

        assert result.exit_code == 0, result.output
        assert list(json.loads(result.output)) == ["genhealth"]

    def test_status_unreadable_lock_hold_sink_prints_nothing_extra(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        add_ticket(TicketTask(ticket_id="GEN-303", client="genhealth"))
        not_a_dir = tmp_dev_queue / "regular-file"
        not_a_dir.write_text("")
        monkeypatch.setattr("cw.cli.dev_queue.status.state_dir", lambda: not_a_dir)

        result = CliRunner().invoke(main, ["dev-queue", "status"])

        assert result.exit_code == 0, result.output
        assert "Longest completed lock hold" not in result.output


# ---------------------------------------------------------------------------
# TestDevQueueLaneBreakdownOccupants — occupant line in dev-queue status (#1243)
# ---------------------------------------------------------------------------


def _patch_tick_for(monkeypatch: pytest.MonkeyPatch, client_name: str) -> None:
    """Force a fresh, non-skip tick for *client_name* so lane breakdown renders.

    A one-client caller of the shared ``tests.conftest._patch_ticks`` (#2696).
    """
    _patch_ticks(monkeypatch, {client_name: {"cap": 2}})


def _write_orchestrator_yaml(tmp_orchestrator_config: Path, body: str) -> None:
    """Write an orchestrator.yaml under the redirected config dir."""
    config_dir = tmp_orchestrator_config / ".claude-workspace"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "orchestrator.yaml").write_text(body)


class TestDevQueueLaneBreakdownOccupants:
    """dev-queue status names lane occupants when a lane is noteworthy (#1243)."""

    def test_default_lane_signoff_at_cap_renders_occupant_line(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A signoff-parked default-lane ticket surfaces a 'lane full' occupant line."""
        # load_orchestrator_config() auto-creates orchestrator.yaml with
        # default_ceiling=2 when absent -- pin it to 1 so the single
        # signoff-parked occupant is genuinely at cap (matches the ticket's
        # own worked example), not merely noteworthy-with-headroom.
        _write_orchestrator_yaml(
            tmp_orchestrator_config,
            "default_ceiling: 1\nper_client_ceiling: {}\n",
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-5175",
                client="genhealth",
                status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            )
        )
        _patch_tick_for(monkeypatch, "genhealth")
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "lane full: GEN-5175 (awaiting_operator_signoff)" in result.output

    def test_freed_dependency_hold_is_not_a_lane_occupant(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2321: the breakdown counts occupants with ``occupies_lane_slot``.

        A dependency hold with a PR id is still a blocked row (the lane is
        noteworthy) but frees its slot, so it is not listed as an occupant and
        the lane is not reported full.
        """
        _write_orchestrator_yaml(
            tmp_orchestrator_config,
            "default_ceiling: 2\nper_client_ceiling: {}\n",
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-HOLD",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="dependency_hold",
                blocked_reason="dependency_unmerged",
                blocked_on_pr=PrRef(number=42),
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-RUN",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
            )
        )
        _patch_tick_for(monkeypatch, "genhealth")
        result = CliRunner().invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "blocked=1" in result.output
        assert "lane occupants: GEN-RUN (running)" in result.output
        assert "GEN-HOLD (blocked_on_user)" not in result.output
        assert "lane full" not in result.output

    def test_default_lane_running_under_cap_output_unchanged(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A single RUNNING task under cap prints no lane line at all (quiet case)."""
        _write_orchestrator_yaml(
            tmp_orchestrator_config,
            "default_ceiling: 2\nper_client_ceiling: {}\n",
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-1",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
            )
        )
        _patch_tick_for(monkeypatch, "genhealth")
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "lane full" not in result.output
        assert "    lane " not in result.output

    def test_default_lane_two_running_at_cap_renders_all_occupants(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two RUNNING tasks at cap render both occupants in the lane-full line."""
        _write_orchestrator_yaml(
            tmp_orchestrator_config,
            "default_ceiling: 2\nper_client_ceiling: {}\n",
        )
        add_ticket(
            TicketTask(
                ticket_id="1195",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="1198",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
            )
        )
        _patch_tick_for(monkeypatch, "genhealth")
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert (
            "lane full: 1195 (running), 1198 (running)" in result.output
            or "lane full: 1198 (running), 1195 (running)" in result.output
        )

    def test_named_lane_quiet_lane_still_prints_base_line_no_occupant_line(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Named-lane client: healthy lane prints base line, noteworthy gets full."""
        ws = tmp_dev_queue / "ws"
        write_clients_yaml(
            ClientSpec(
                "genhealth",
                ws,
                lanes=[
                    {"name": "fast", "max_parallel": 2},
                    {"name": "impl", "max_parallel": 1},
                ],
            )
        )
        # IMPL-1 binds a live (ACTIVE) worker, so it keeps its slot (#3774).
        impl_park = TicketTask(
            ticket_id="IMPL-1",
            client="genhealth",
            lane="impl",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id="sess-impl-live",
        )
        fast_run = TicketTask(
            ticket_id="FAST-1",
            client="genhealth",
            lane="fast",
            status=QueueItemStatus.RUNNING,
        )
        seed_queue([fast_run, impl_park], [bound_session_for(impl_park)])
        _patch_tick_for(monkeypatch, "genhealth")
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "    lane fast:" in result.output
        assert "    lane impl:" in result.output
        # Only the impl lane is noteworthy → exactly one occupant line.
        assert result.output.count("lane full") == 1
        assert "lane full: IMPL-1 (blocked_on_user)" in result.output

    def test_blocked_occupant_under_cap_renders_occupants_not_full(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A blocked occupant with lane headroom is noteworthy but not "full"."""
        ws = tmp_dev_queue / "ws"
        write_clients_yaml(
            ClientSpec("genhealth", ws, lanes=[{"name": "impl", "max_parallel": 3}])
        )
        # IMPL-1 binds a live (ACTIVE) worker, so it keeps its slot (#3774).
        impl_park = TicketTask(
            ticket_id="IMPL-1",
            client="genhealth",
            lane="impl",
            status=QueueItemStatus.BLOCKED_ON_USER,
            session_id="sess-impl-live",
        )
        seed_queue([impl_park], [bound_session_for(impl_park)])
        _patch_tick_for(monkeypatch, "genhealth")
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        # 1 occupant against cap=3 — noteworthy (blocked>0) but not at cap, so
        # the line must not claim the lane is "full".
        assert "lane full" not in result.output
        assert "lane occupants: IMPL-1 (blocked_on_user)" in result.output

    def test_lane_breakdown_client_missing_from_config_falls_back_gracefully(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A queued task for a client absent from clients.yaml falls back to the
        default_ceiling cap and still renders a sensible occupant line."""
        # Pin default_ceiling=1 (load_orchestrator_config() otherwise
        # auto-creates orchestrator.yaml with default_ceiling=2) so the
        # fallback path is deterministically at cap.
        _write_orchestrator_yaml(
            tmp_orchestrator_config,
            "default_ceiling: 1\nper_client_ceiling: {}\n",
        )
        # Inject directly — add_ticket would defer lane validation, but be explicit
        # that this client is not in clients.yaml.
        with _lock():
            store = load_dev_queue()
            store.tasks.append(
                TicketTask(
                    ticket_id="GHOST-1",
                    client="ghost-client",
                    status=QueueItemStatus.RUNNING,
                )
            )
            save_dev_queue(store)
        _patch_tick_for(monkeypatch, "ghost-client")
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        # Fallback cap is the config default_ceiling (1); one RUNNING task
        # fills it, so the default lane is noteworthy despite the missing
        # client config.
        assert "lane full: GHOST-1 (running)" in result.output


class TestLaneCapsForClient:
    """Direct unit tests for _lane_caps_for_client (#1243)."""

    def test_lane_caps_for_client_no_lanes_uses_ceiling_not_max_parallel_default(
        self,
        tmp_dev_queue: Path,
    ) -> None:
        """No declared lanes → single default lane capped at the client ceiling."""
        from cw.cli.dev_queue.status import _lane_caps_for_client

        config = OrchestratorConfig(default_ceiling=3)
        assert _lane_caps_for_client("genhealth", config, load_clients()) == {
            DEFAULT_LANE: 3
        }

    def test_lane_caps_for_client_named_lanes_uses_max_parallel(
        self,
        tmp_dev_queue: Path,
    ) -> None:
        """Declared lanes → each lane's max_parallel is its cap."""
        from cw.cli.dev_queue.status import _lane_caps_for_client

        ws = tmp_dev_queue / "ws"
        write_clients_yaml(
            ClientSpec("genhealth", ws, lanes=[{"name": "impl", "max_parallel": 2}])
        )
        config = OrchestratorConfig(default_ceiling=1)
        assert _lane_caps_for_client("genhealth", config, load_clients()) == {"impl": 2}

    def test_lane_caps_for_client_unknown_client_falls_back_to_default_ceiling(
        self,
        tmp_dev_queue: Path,
    ) -> None:
        """Unknown client → single default lane at the config default ceiling."""
        from cw.cli.dev_queue.status import _lane_caps_for_client

        config = OrchestratorConfig(default_ceiling=5)
        assert _lane_caps_for_client("ghost-client", config, {}) == {DEFAULT_LANE: 5}


# ---------------------------------------------------------------------------
# TestStatusFreshnessSubline — freshness block surfaced in dev-queue status (#820)
# ---------------------------------------------------------------------------


class TestStatusFreshnessSubline:
    def test_non_main_head_subline(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """non_main_head tick shows branch name and fix command."""
        from pathlib import Path

        from cw.models import ClientConfig
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-100", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_NON_MAIN_HEAD,
            blocked_branch="docs/foo",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        ws = Path("/repo/my-client")
        monkeypatch.setattr(
            "cw.cli._freshness.get_client",
            lambda name: ClientConfig(
                name=name, workspace_path=ws, default_branch="main"
            ),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "docs/foo" in result.output
        assert "(not main)" in result.output
        assert "git -C /repo/my-client checkout main" in result.output

    def test_non_main_head_detached(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """non_main_head with blocked_branch=None shows '(detached)'."""
        from pathlib import Path

        from cw.models import ClientConfig
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-101", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_NON_MAIN_HEAD,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        monkeypatch.setattr(
            "cw.cli._freshness.get_client",
            lambda name: ClientConfig(
                name=name,
                workspace_path=Path("/repo/my-client"),
                default_branch="main",
            ),
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "(detached)" in result.output

    def test_non_main_head_get_client_fallback(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Falls back to 'main'/client_name when get_client raises CwError."""
        from cw.exceptions import CwError
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-200", client="unknown-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_NON_MAIN_HEAD,
            blocked_branch="feat/x",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"unknown-client": tick},
        )
        msg = "not found"

        def _raise(_name: str) -> None:
            raise CwError(msg)

        monkeypatch.setattr("cw.cli._freshness.get_client", _raise)
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "feat/x" in result.output
        # fallback: client_name is used as ws_path, 'main' as default_branch
        assert "git -C unknown-client checkout main" in result.output

    def test_main_behind_origin_subline(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """main_behind_origin tick shows 'main behind origin' subline."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-102", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_MAIN_BEHIND,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "main behind origin" in result.output
        assert "auto-ff pending/failed" in result.output

    def test_structured_failure_subline_for_blocked_ticket(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A structured auto-ff failure keeps the blocked-ticket wording."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-104", client="my-client"))
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=datetime.now(UTC),
            freshness_detail="dirty_tree: main checkout has uncommitted changes",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )

        result = CliRunner().invoke(main, ["dev-queue", "status"])

        assert result.exit_code == 0, result.output
        assert "auto-fast-forward failed (dirty_tree)" in result.output
        assert "pending blocked; ticket skipped" in result.output

    def test_fetch_failure_warning_when_dispatch_proceeded(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A fail-open fetch warning says dispatch proceeded, not blocked."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-105", client="my-client"))
        tick = TickSummary(
            claimed=1,
            pending=0,
            running=1,
            cap=3,
            skip_reason=DispatchSkipReason.NONE,
            tick_at=datetime.now(UTC),
            freshness_detail="auth_failed: fatal: Authentication failed",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )

        result = CliRunner().invoke(main, ["dev-queue", "status"])

        assert result.exit_code == 0, result.output
        assert "freshness check failed (auth_failed)" in result.output
        assert "dispatch proceeded" in result.output
        assert "fatal: Authentication failed" in result.output

    def test_non_freshness_skip_no_subline(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-FRESHNESS_GATE skip reasons produce no freshness subline."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-103", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason="no_pending",
            tick_at=now,
            freshness_detail=None,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "⚠" not in result.output

    def test_json_non_main_head(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json emits dict with skip_reason, freshness_detail, blocked_branch."""
        from cw.orchestrate import TickSummary

        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_NON_MAIN_HEAD,
            blocked_branch="docs/foo",
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert "my-client" in data
        assert data["my-client"]["skip_reason"] == DispatchSkipReason.FRESHNESS_GATE
        assert data["my-client"]["freshness_detail"] == FRESHNESS_NON_MAIN_HEAD
        assert data["my-client"]["blocked_branch"] == "docs/foo"

    def test_json_empty_when_no_ticks(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json emits {} when there are no tick events."""
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            dict,
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {}

    def test_json_client_filter_applied(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--json respects --client filter, returning only matching client."""
        from cw.orchestrate import TickSummary

        now = datetime.now(UTC)
        tick_a = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_NON_MAIN_HEAD,
            blocked_branch=None,
        )
        tick_b = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_MAIN_BEHIND,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"client-a": tick_a, "client-b": tick_b},
        )
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "status", "--json", "--client", "client-a"]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert list(data.keys()) == ["client-a"]
        assert "client-b" not in data

    def test_dirty_checkout_subline(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """freshness_detail='main_dirty_checkout' → subline mentions dirty (#766)."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-110", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_MAIN_DIRTY_CHECKOUT,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "dirty" in result.output

    def test_diverged_subline(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """freshness_detail='main_diverged_from_origin' → subline mentions diverged."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-111", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_MAIN_DIVERGED,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "diverged" in result.output

    def test_detached_subline(
        self,
        tmp_dev_queue: Path,
        tmp_orchestrator_config: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """freshness_detail='main_detached_head' → subline mentions detached (#964)."""
        from cw.orchestrate import TickSummary

        add_ticket(TicketTask(ticket_id="GEN-112", client="my-client"))
        now = datetime.now(UTC)
        tick = TickSummary(
            claimed=0,
            pending=1,
            running=0,
            cap=3,
            skip_reason=DispatchSkipReason.FRESHNESS_GATE,
            tick_at=now,
            freshness_detail=FRESHNESS_MAIN_DETACHED,
            blocked_branch=None,
        )
        monkeypatch.setattr(
            "cw.cli.dev_queue.status.client_tick_snapshots",
            lambda _events: {"my-client": tick},
        )
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "detached" in result.output


# ---------------------------------------------------------------------------
# TestDispatchPlanPersistence
# ---------------------------------------------------------------------------


class TestDispatchPlanPersistence:
    """Save/load round-trip and missing-file behaviour for the dispatch plan."""

    def test_load_when_missing_returns_none(self, tmp_dev_queue: Path) -> None:
        assert load_plan() is None

    def test_save_roundtrip(self, tmp_dev_queue: Path) -> None:
        plan = DispatchPlan(
            tasks=[
                TicketTask(ticket_id="GEN-100", client="genhealth"),
                TicketTask(ticket_id="GEN-101", client="genhealth"),
            ],
            grouping_hints={"GEN-100": "shared dependency with GEN-101"},
        )
        save_plan(plan)
        loaded = load_plan()
        assert loaded is not None
        assert [t.ticket_id for t in loaded.tasks] == ["GEN-100", "GEN-101"]
        assert loaded.grouping_hints == {"GEN-100": "shared dependency with GEN-101"}

    def test_save_overwrites_previous_plan(self, tmp_dev_queue: Path) -> None:
        save_plan(DispatchPlan(tasks=[TicketTask(ticket_id="X-1", client="c")]))
        save_plan(
            DispatchPlan(
                tasks=[
                    TicketTask(ticket_id="Y-1", client="c"),
                    TicketTask(ticket_id="Y-2", client="c"),
                ]
            )
        )
        loaded = load_plan()
        assert loaded is not None
        assert [t.ticket_id for t in loaded.tasks] == ["Y-1", "Y-2"]

    def test_load_malformed_json_returns_none(self, tmp_dev_queue: Path) -> None:
        plan_path().parent.mkdir(parents=True, exist_ok=True)
        plan_path().write_text("not valid json")
        assert load_plan() is None

    def test_load_invalid_schema_returns_none(self, tmp_dev_queue: Path) -> None:
        plan_path().parent.mkdir(parents=True, exist_ok=True)
        plan_path().write_text('{"tasks": [{"missing": "fields"}]}')
        assert load_plan() is None

    def test_plan_path_returns_configured_path(self, tmp_dev_queue: Path) -> None:
        path = plan_path()
        assert path == tmp_dev_queue / "dev_plan.json"


# ---------------------------------------------------------------------------
# TestConcurrentAccess
# ---------------------------------------------------------------------------


_RACE_WRITER_COUNT = 4
_RACE_READER_COUNT = 4
_RACE_DURATION_SECONDS = 0.4
_RACE_SEED_TICKETS = 40


class TestConcurrentAccess:
    """Concurrent writers + readers must never observe a partial JSON file."""

    def test_reader_never_sees_partial_write(self, tmp_dev_queue: Path) -> None:
        # Seed enough tasks that the serialized file is large enough for a
        # truncating writer to race a reader mid-flight.
        for i in range(_RACE_SEED_TICKETS):
            add_ticket(TicketTask(ticket_id=f"GEN-{i}", client="genhealth"))

        stop = threading.Event()
        reader_errors: list[BaseException] = []

        def writer() -> None:
            while not stop.is_set():
                store = load_dev_queue()
                save_dev_queue(store)

        def reader() -> None:
            while not stop.is_set():
                try:
                    load_dev_queue()
                except (
                    ValueError,
                    OSError,
                ) as exc:  # ValueError covers json.JSONDecodeError
                    reader_errors.append(exc)

        threads = [
            threading.Thread(target=writer, daemon=True)
            for _ in range(_RACE_WRITER_COUNT)
        ] + [
            threading.Thread(target=reader, daemon=True)
            for _ in range(_RACE_READER_COUNT)
        ]
        for t in threads:
            t.start()
        time.sleep(_RACE_DURATION_SECONDS)
        stop.set()
        for t in threads:
            t.join(timeout=5)
        # A hung worker would otherwise pass the asserts below (#4350).
        assert not any(t.is_alive() for t in threads)

        assert not reader_errors, (
            f"Reader observed {len(reader_errors)} partial writes: {reader_errors[:3]}"
        )

    def test_save_plan_reader_never_sees_partial_write(
        self, tmp_dev_queue: Path
    ) -> None:
        seed = DispatchPlan(
            tasks=[
                TicketTask(ticket_id=f"GEN-{i}", client="genhealth")
                for i in range(_RACE_SEED_TICKETS)
            ]
        )
        save_plan(seed)

        stop = threading.Event()
        reader_errors: list[BaseException] = []

        def writer() -> None:
            while not stop.is_set():
                save_plan(seed)

        # load_plan() intentionally swallows parse errors and returns
        # None, so the reader thread must call the validator directly
        # to expose partial-write observations.
        def reader() -> None:
            path = plan_path()
            while not stop.is_set():
                try:
                    DispatchPlan.model_validate_json(path.read_text())
                except (ValueError, OSError) as exc:
                    reader_errors.append(exc)

        threads = [
            threading.Thread(target=writer, daemon=True)
            for _ in range(_RACE_WRITER_COUNT)
        ] + [
            threading.Thread(target=reader, daemon=True)
            for _ in range(_RACE_READER_COUNT)
        ]
        for t in threads:
            t.start()
        time.sleep(_RACE_DURATION_SECONDS)
        stop.set()
        for t in threads:
            t.join(timeout=5)
        # A hung worker would otherwise pass the asserts below (#4350).
        assert not any(t.is_alive() for t in threads)

        assert not reader_errors, (
            f"Reader observed {len(reader_errors)} partial writes: {reader_errors[:3]}"
        )


# ---------------------------------------------------------------------------
# TestAddTicketDedupe
# ---------------------------------------------------------------------------


class TestAddTicketDedupe:
    def test_returns_true_on_insert(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="GEN-1", client="genhealth")
        result = add_ticket(task)
        assert result is True

    def test_returns_false_on_pending_duplicate(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="GEN-1", client="genhealth")
        add_ticket(task)
        duplicate = TicketTask(ticket_id="GEN-1", client="genhealth")
        result = add_ticket(duplicate)
        assert result is False
        store = load_dev_queue()
        assert len(store.tasks) == 1

    def test_returns_false_on_running_duplicate(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="GEN-2", client="genhealth", status=QueueItemStatus.RUNNING
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        duplicate = TicketTask(ticket_id="GEN-2", client="genhealth")
        result = add_ticket(duplicate)
        assert result is False
        store2 = load_dev_queue()
        assert len(store2.tasks) == 1

    def test_blocks_completed_duplicate(self, tmp_dev_queue: Path) -> None:
        """Existing COMPLETED entry blocks re-adding (terminal-sibling dedup, #876)."""
        completed = TicketTask(
            ticket_id="GEN-3", client="genhealth", status=QueueItemStatus.COMPLETED
        )
        save_dev_queue(DevQueueStore(tasks=[completed]))
        new_task = TicketTask(ticket_id="GEN-3", client="genhealth")
        result = add_ticket(new_task)
        assert result is False
        store2 = load_dev_queue()
        assert len(store2.tasks) == 1

    def test_blocks_cancelled_duplicate(self, tmp_dev_queue: Path) -> None:
        """Existing CANCELLED entry blocks re-adding (terminal-sibling dedup, #876)."""
        cancelled = TicketTask(
            ticket_id="GEN-4", client="genhealth", status=QueueItemStatus.CANCELLED
        )
        save_dev_queue(DevQueueStore(tasks=[cancelled]))
        new_task = TicketTask(ticket_id="GEN-4", client="genhealth")
        result = add_ticket(new_task)
        assert result is False
        store2 = load_dev_queue()
        assert len(store2.tasks) == 1

    def test_allows_different_stage_after_completed(self, tmp_dev_queue: Path) -> None:
        """COMPLETED PLAN-stage row does NOT block adding an IMPL-stage row (#876)."""
        completed_plan = TicketTask(
            ticket_id="GEN-5",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[completed_plan]))
        impl_task = TicketTask(ticket_id="GEN-5", client="genhealth", stage=Stage.IMPL)
        result = add_ticket(impl_task)
        assert result is True
        store2 = load_dev_queue()
        assert len(store2.tasks) == 2


# ---------------------------------------------------------------------------
# Shared helper: lane-aware client setup
# ---------------------------------------------------------------------------


def _setup_client_with_lanes(
    tmp_config_dir: Path, tmp_path: Path, client_name: str, lanes: list[str]
) -> None:
    """Write clients.yaml with named lanes for a client."""
    write_clients_yaml(
        ClientSpec(
            client_name,
            tmp_path / "ws",
            lanes=[{"name": ln, "max_parallel": 1} for ln in lanes],
        ),
        ensure_workspaces=True,
    )


# ---------------------------------------------------------------------------
# TestAddTicketLaneValidation
# ---------------------------------------------------------------------------


class TestAddTicketLaneValidation:
    """add_ticket rejects tasks whose lane is not declared for the client."""

    @pytest.fixture
    def patched_queue(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Patch queue file paths to tmp_path."""
        monkeypatch.setattr("cw.config.DEV_QUEUE_FILE", tmp_path / "dev_queue.json")
        monkeypatch.setattr("cw.config.DEV_QUEUE_LOCK", tmp_path / ".dev_queue.lock")
        return tmp_path

    def test_undeclared_lane_raises_lane_not_found_error(
        self, patched_queue: Path, tmp_config_dir: Path
    ) -> None:
        """add_ticket raises LaneNotFoundError for an undeclared lane."""
        from cw.exceptions import LaneNotFoundError

        _setup_client_with_lanes(
            tmp_config_dir, patched_queue, "genhealth", ["default"]
        )
        task = TicketTask(ticket_id="GEN-10", client="genhealth", lane="fast")
        with pytest.raises(LaneNotFoundError, match="Lane 'fast' is not declared"):
            add_ticket(task)

    def test_declared_lane_is_accepted(
        self, patched_queue: Path, tmp_config_dir: Path
    ) -> None:
        """add_ticket accepts a task whose lane is declared for the client."""
        _setup_client_with_lanes(
            tmp_config_dir, patched_queue, "genhealth", ["default", "fast"]
        )
        task = TicketTask(ticket_id="GEN-11", client="genhealth", lane="fast")
        result = add_ticket(task)
        assert result is True
        store = load_dev_queue()
        assert store.tasks[0].lane == "fast"

    def test_unknown_client_skips_lane_validation(self, patched_queue: Path) -> None:
        """add_ticket skips lane validation when the client is not in clients.yaml."""
        task = TicketTask(ticket_id="GEN-12", client="unknown-client", lane="fast")
        result = add_ticket(task)
        assert result is True
        store = load_dev_queue()
        assert store.tasks[0].lane == "fast"


# ---------------------------------------------------------------------------
# Shared helper: pipeline-aware client setup (GitHub #1682)
# ---------------------------------------------------------------------------


def _setup_client_with_pipeline_stages(
    tmp_config_dir: Path,
    tmp_path: Path,
    stages: list[str],
    lane: str | None = None,
    lane_stages: list[str] | None = None,
) -> None:
    """Write clients.yaml with a restricted pipeline for 'genhealth'.

    When ``lane`` is given (with ``lane_stages``), also emits a ``lanes:``
    block declaring that lane with its own ``pipeline.stages`` override
    (#2216) -- omitting both kwargs produces byte-identical YAML to before.
    """
    lanes: list[dict[str, object]] = []
    if lane is not None:
        assert lane_stages is not None
        lanes.append(
            {
                "name": lane,
                "max_parallel": 1,
                "pipeline": {"stages": list(lane_stages)},
            }
        )
    write_clients_yaml(
        ClientSpec(
            "genhealth",
            tmp_path / "ws",
            lanes=lanes,
            extra=pipeline_stages_extra(*stages),
        ),
        ensure_workspaces=True,
    )


# ---------------------------------------------------------------------------
# TestValidateStageInPipeline
# ---------------------------------------------------------------------------


class TestValidateStageInPipeline:
    """Unit tests for the shared ``_validate_stage_in_pipeline`` helper."""

    def test_stage_in_pipeline_does_not_raise(self) -> None:
        from cw.dev_queue.crud import _validate_stage_in_pipeline

        _validate_stage_in_pipeline(
            Stage.IMPL, [Stage.PLAN, Stage.IMPL, Stage.REVIEW], client="genhealth"
        )

    def test_stage_not_in_pipeline_raises(self) -> None:
        from cw.dev_queue.crud import _validate_stage_in_pipeline
        from cw.exceptions import RequeueStageError

        with pytest.raises(
            RequeueStageError,
            match=r"Stage 'review' is not in the pipeline for client 'genhealth'\.",
        ):
            _validate_stage_in_pipeline(
                Stage.REVIEW, [Stage.PLAN, Stage.IMPL], client="genhealth"
            )


# ---------------------------------------------------------------------------
# TestAddTicketStagePlacement (GitHub #1682)
# ---------------------------------------------------------------------------


class TestAddTicketStagePlacement:
    """add_ticket places a task at an explicit stage, mirroring requeue --stage."""

    @pytest.fixture
    def patched_queue(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Patch queue file paths to tmp_path."""
        monkeypatch.setattr("cw.config.DEV_QUEUE_FILE", tmp_path / "dev_queue.json")
        monkeypatch.setattr("cw.config.DEV_QUEUE_LOCK", tmp_path / ".dev_queue.lock")
        return tmp_path

    def test_add_ticket_default_stage_is_plan_and_high_water_unset(
        self, patched_queue: Path, tmp_config_dir: Path
    ) -> None:
        """Omitting stage preserves today's default behavior exactly."""
        _setup_client_with_pipeline_stages(
            tmp_config_dir, patched_queue, ["plan", "impl", "review", "finalize"]
        )
        task = TicketTask(ticket_id="GEN-20", client="genhealth")
        result = add_ticket(task)
        assert result is True
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.PLAN
        assert store.tasks[0].stage_high_water is None

    def test_add_ticket_with_stage_override_lands_at_stage_and_raises_high_water(
        self, patched_queue: Path, tmp_config_dir: Path
    ) -> None:
        _setup_client_with_pipeline_stages(
            tmp_config_dir, patched_queue, ["plan", "impl", "review", "finalize"]
        )
        task = TicketTask(ticket_id="GEN-21", client="genhealth", stage=Stage.IMPL)
        result = add_ticket(task)
        assert result is True
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.IMPL
        assert store.tasks[0].stage_high_water == Stage.IMPL
        assert store.tasks[0].status == QueueItemStatus.PENDING

    def test_add_ticket_stage_not_in_client_pipeline_raises(
        self, patched_queue: Path, tmp_config_dir: Path
    ) -> None:
        from cw.exceptions import RequeueStageError

        _setup_client_with_pipeline_stages(
            tmp_config_dir, patched_queue, ["plan", "impl"]
        )
        task = TicketTask(ticket_id="GEN-22", client="genhealth", stage=Stage.REVIEW)
        with pytest.raises(RequeueStageError, match="not in the pipeline"):
            add_ticket(task)

    def test_add_ticket_unknown_client_skips_stage_validation(
        self, patched_queue: Path
    ) -> None:
        """add_ticket skips stage validation when the client is not in clients.yaml."""
        task = TicketTask(ticket_id="GEN-23", client="unknown-client", stage=Stage.IMPL)
        result = add_ticket(task)
        assert result is True
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.IMPL

    def test_add_ticket_honors_lane_pipeline_stages_override(
        self, patched_queue: Path, tmp_config_dir: Path
    ) -> None:
        """A lane's pipeline.stages override, not the client default,
        governs (#2216)."""
        _setup_client_with_pipeline_stages(
            tmp_config_dir,
            patched_queue,
            ["plan", "impl"],
            lane="wide",
            lane_stages=["plan", "impl", "review", "finalize"],
        )
        task = TicketTask(
            ticket_id="GEN-24", client="genhealth", lane="wide", stage=Stage.REVIEW
        )
        result = add_ticket(task)
        assert result is True
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.REVIEW


# ---------------------------------------------------------------------------
# TestRemoveTicket
# ---------------------------------------------------------------------------


class TestRemoveTicket:
    def test_removes_single_match(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="TKT-10", client="genhealth")
        save_dev_queue(DevQueueStore(tasks=[task]))
        remove_ticket("TKT-10", "genhealth")
        store = load_dev_queue()
        assert len(store.tasks) == 0

    def test_remove_ticket_returns_removed_rows(self, tmp_dev_queue: Path) -> None:
        """The CLI warns from the rows deleted under the lock (#4051)."""
        pending = TicketTask(ticket_id="TKT-RET", client="genhealth")
        parked = TicketTask(
            ticket_id="TKT-RET",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="terminal_sibling",
        )
        other = TicketTask(ticket_id="TKT-OTHER", client="genhealth")
        save_dev_queue(DevQueueStore(tasks=[pending, parked, other]))
        by_disposition = remove_ticket(
            "TKT-RET", "genhealth", disposition="terminal_sibling"
        )
        assert [t.disposition for t in by_disposition] == ["terminal_sibling"]
        by_status = remove_ticket(
            "TKT-RET", "genhealth", status=QueueItemStatus.PENDING
        )
        assert [t.ticket_id for t in by_status] == ["TKT-RET"]
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-OTHER"]
        dup_a = TicketTask(ticket_id="TKT-ALL", client="genhealth", priority=1)
        dup_b = TicketTask(ticket_id="TKT-ALL", client="genhealth", priority=2)
        save_dev_queue(DevQueueStore(tasks=[dup_a, dup_b]))
        removed = remove_ticket("TKT-ALL", "genhealth", remove_all=True)
        assert [t.priority for t in removed] == [1, 2]
        save_dev_queue(DevQueueStore(tasks=[other]))
        single = remove_ticket("TKT-OTHER", "genhealth")
        assert [t.ticket_id for t in single] == ["TKT-OTHER"]

    def test_raises_on_zero_match(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        pattern = "No dev-queue task found for ticket 'TKT-99' in client 'genhealth'"
        with pytest.raises(CwError, match=pattern):
            remove_ticket("TKT-99", "genhealth")

    def test_raises_on_multi_match_without_remove_all(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(ticket_id="TKT-5", client="genhealth"),
            TicketTask(ticket_id="TKT-5", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        pattern = r"Multiple dev-queue tasks \(2\) match ticket 'TKT-5'"
        with pytest.raises(CwError, match=pattern):
            remove_ticket("TKT-5", "genhealth")

    def test_removes_all_with_remove_all_flag(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(ticket_id="TKT-5", client="genhealth"),
            TicketTask(ticket_id="TKT-5", client="genhealth"),
            TicketTask(ticket_id="TKT-6", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        remove_ticket("TKT-5", "genhealth", remove_all=True)
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].ticket_id == "TKT-6"

    def test_emits_task_deleted_operator_remove(
        self,
        tmp_dev_queue: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """remove_ticket emits task.deleted reason=operator_remove with payload."""
        events = capture_events("cw.dev_queue.crud", OrchestratorEventType.TASK_DELETED)
        task = TicketTask(
            ticket_id="TKT-DEL1",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            stage=Stage.REVIEW,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        remove_ticket("TKT-DEL1", "genhealth")
        assert len(events) == 1
        etype, payload, corr = events[0]
        assert etype == OrchestratorEventType.TASK_DELETED
        assert corr == "TKT-DEL1"
        assert payload["ticket_id"] == "TKT-DEL1"
        assert payload["client"] == "genhealth"
        assert payload["stage"] == Stage.REVIEW
        assert payload["status_at_deletion"] == QueueItemStatus.BLOCKED_ON_USER
        assert payload["reason"] == "operator_remove"

    def test_remove_all_emits_one_event_per_task(
        self,
        tmp_dev_queue: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """remove_all removing N tasks emits N task.deleted events (Decision 2)."""
        events = capture_events("cw.dev_queue.crud", OrchestratorEventType.TASK_DELETED)
        tasks = [
            TicketTask(ticket_id="TKT-DUP", client="genhealth"),
            TicketTask(ticket_id="TKT-DUP", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        remove_ticket("TKT-DUP", "genhealth", remove_all=True)
        assert len(events) == 2
        assert all(
            p["reason"] == "operator_remove" and p["ticket_id"] == "TKT-DUP"
            for _, p, _ in events
        )

    def test_status_filter_removes_only_matching_row(self, tmp_dev_queue: Path) -> None:
        """GitHub #2100: --status narrows a multi-match remove to one row."""
        tasks = [
            TicketTask(
                ticket_id="TKT-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="terminal_sibling",
            ),
            TicketTask(
                ticket_id="TKT-SIB",
                client="genhealth",
                status=QueueItemStatus.COMPLETED,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        remove_ticket("TKT-SIB", "genhealth", status=QueueItemStatus.BLOCKED_ON_USER)
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].status == QueueItemStatus.COMPLETED

    def test_disposition_filter_removes_only_matching_row(
        self, tmp_dev_queue: Path
    ) -> None:
        """GitHub #2100: --disposition narrows a multi-match remove to one row.

        The exact stuck-duplicate shape the issue reports: two BLOCKED_ON_USER
        rows for the same ticket, one a terminal_sibling park and one a
        genuine human-gated park -- --all would delete both.
        """
        tasks = [
            TicketTask(
                ticket_id="TKT-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="terminal_sibling",
            ),
            TicketTask(
                ticket_id="TKT-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="awaiting_operator",
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        remove_ticket("TKT-SIB", "genhealth", disposition="terminal_sibling")
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].disposition == "awaiting_operator"

    def test_combined_status_and_disposition_filter(self, tmp_dev_queue: Path) -> None:
        """status and disposition selectors AND together (#2100)."""
        tasks = [
            TicketTask(
                ticket_id="TKT-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="terminal_sibling",
            ),
            TicketTask(
                ticket_id="TKT-SIB",
                client="genhealth",
                status=QueueItemStatus.COMPLETED,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        remove_ticket(
            "TKT-SIB",
            "genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="terminal_sibling",
        )
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].status == QueueItemStatus.COMPLETED

    def test_status_filter_matching_nothing_raises_with_selector_in_message(
        self, tmp_dev_queue: Path
    ) -> None:
        task = TicketTask(
            ticket_id="TKT-SIB", client="genhealth", status=QueueItemStatus.COMPLETED
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        with pytest.raises(CwError, match=r"status=blocked_on_user"):
            remove_ticket(
                "TKT-SIB", "genhealth", status=QueueItemStatus.BLOCKED_ON_USER
            )

    def test_multi_match_error_suggests_selectors_when_none_given(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(ticket_id="TKT-5", client="genhealth"),
            TicketTask(ticket_id="TKT-5", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        with pytest.raises(CwError, match=r"--status/--disposition"):
            remove_ticket("TKT-5", "genhealth")

    def test_multi_match_error_omits_selector_suggestion_when_already_narrowed(
        self, tmp_dev_queue: Path
    ) -> None:
        """A selector that still leaves >1 match suggests only --all, not
        itself again."""
        tasks = [
            TicketTask(
                ticket_id="TKT-5",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
            ),
            TicketTask(
                ticket_id="TKT-5",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        with pytest.raises(
            CwError, match=r"pass --all to remove all matching rows"
        ) as exc_info:
            remove_ticket("TKT-5", "genhealth", status=QueueItemStatus.BLOCKED_ON_USER)
        assert "--status/--disposition" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# TestClearTickets
# ---------------------------------------------------------------------------


class TestClearTickets:
    def test_clears_all_for_client_without_status(self, tmp_dev_queue: Path) -> None:
        """With no status, occupied-lane rows are excluded by default (#2003)
        -- only the PENDING row for the client is eligible here."""
        tasks = [
            TicketTask(ticket_id="TKT-A", client="genhealth"),
            TicketTask(ticket_id="TKT-B", client="genhealth"),
            TicketTask(ticket_id="TKT-C", client="other"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        clear_tickets("genhealth")
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].client == "other"

    def test_clears_by_status_filter(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(
                ticket_id="TKT-P", client="genhealth", status=QueueItemStatus.PENDING
            ),
            TicketTask(
                ticket_id="TKT-R",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
            ),
            TicketTask(
                ticket_id="TKT-C",
                client="genhealth",
                status=QueueItemStatus.COMPLETED,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        clear_tickets("genhealth", status=QueueItemStatus.PENDING)
        store = load_dev_queue()
        ticket_ids = [t.ticket_id for t in store.tasks]
        assert "TKT-P" not in ticket_ids
        assert "TKT-R" in ticket_ids
        assert "TKT-C" in ticket_ids

    def test_returns_removed_tasks_not_count(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(ticket_id="TKT-1", client="genhealth"),
            TicketTask(ticket_id="TKT-2", client="genhealth"),
            TicketTask(ticket_id="TKT-3", client="other"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        removed = clear_tickets("genhealth")
        assert isinstance(removed, list)
        assert all(isinstance(t, TicketTask) for t in removed)
        assert len(removed) == 2

    def test_emits_task_deleted_operator_clear_per_task(
        self,
        tmp_dev_queue: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """clear_tickets emits one task.deleted (reason=operator_clear) per removed."""
        events = capture_events("cw.dev_queue.crud", OrchestratorEventType.TASK_DELETED)
        tasks = [
            TicketTask(ticket_id="TKT-CL1", client="genhealth"),
            TicketTask(ticket_id="TKT-CL2", client="genhealth"),
            TicketTask(ticket_id="TKT-CL3", client="other"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        clear_tickets("genhealth")
        assert len(events) == 2
        removed_ids = {p["ticket_id"] for _, p, _ in events}
        assert removed_ids == {"TKT-CL1", "TKT-CL2"}
        assert all(p["reason"] == "operator_clear" for _, p, _ in events)
        corrs = {corr for _, _, corr in events}
        assert corrs == {"TKT-CL1", "TKT-CL2"}

    def test_clear_by_status_emits_per_removed(
        self,
        tmp_dev_queue: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Status-filtered clear emits task.deleted only for removed tasks."""
        events = capture_events("cw.dev_queue.crud", OrchestratorEventType.TASK_DELETED)
        tasks = [
            TicketTask(
                ticket_id="TKT-SP",
                client="genhealth",
                status=QueueItemStatus.PENDING,
            ),
            TicketTask(
                ticket_id="TKT-SR",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        clear_tickets("genhealth", status=QueueItemStatus.PENDING)
        assert len(events) == 1
        _, payload, _ = events[0]
        assert payload["ticket_id"] == "TKT-SP"
        assert payload["status_at_deletion"] == QueueItemStatus.PENDING
        assert payload["reason"] == "operator_clear"

    def test_default_clear_excludes_occupied_lane_statuses(
        self, tmp_dev_queue: Path
    ) -> None:
        """No --status: every OCCUPIED_LANE_STATUSES row is excluded from the
        sweep, regardless of age -- only PENDING is removed (#2003)."""
        tasks = [
            TicketTask(
                ticket_id=f"TKT-{status.value}", client="genhealth", status=status
            )
            for status in sorted(OCCUPIED_LANE_STATUSES)
        ]
        pending = TicketTask(
            ticket_id="TKT-pending", client="genhealth", status=QueueItemStatus.PENDING
        )
        save_dev_queue(DevQueueStore(tasks=[*tasks, pending]))

        removed = clear_tickets("genhealth")

        assert [t.ticket_id for t in removed] == ["TKT-pending"]
        remaining_ids = {t.ticket_id for t in load_dev_queue().tasks}
        assert remaining_ids == {t.ticket_id for t in tasks}

    def test_explicit_status_running_clears_running_rows(
        self, tmp_dev_queue: Path
    ) -> None:
        """Naming RUNNING explicitly via --status targets it for deletion
        instead of skipping it (#2003)."""
        running = TicketTask(
            ticket_id="TKT-run", client="genhealth", status=QueueItemStatus.RUNNING
        )
        pending = TicketTask(
            ticket_id="TKT-pend", client="genhealth", status=QueueItemStatus.PENDING
        )
        save_dev_queue(DevQueueStore(tasks=[running, pending]))

        removed = clear_tickets("genhealth", status=QueueItemStatus.RUNNING)

        assert [t.ticket_id for t in removed] == ["TKT-run"]
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-pend"]

    def test_explicit_status_blocked_on_user_clears_it(
        self, tmp_dev_queue: Path
    ) -> None:
        blocked = TicketTask(
            ticket_id="TKT-blocked",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[blocked]))

        removed = clear_tickets("genhealth", status=QueueItemStatus.BLOCKED_ON_USER)

        assert [t.ticket_id for t in removed] == ["TKT-blocked"]
        assert load_dev_queue().tasks == []

    def test_explicit_status_awaiting_operator_signoff_clears_it(
        self, tmp_dev_queue: Path
    ) -> None:
        signoff = TicketTask(
            ticket_id="TKT-signoff",
            client="genhealth",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[signoff]))

        removed = clear_tickets(
            "genhealth", status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        )

        assert [t.ticket_id for t in removed] == ["TKT-signoff"]
        assert load_dev_queue().tasks == []

    def test_clear_tickets_derives_candidates_exactly_once(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """clear_tickets must not re-derive the candidate set after computing
        it once under ``_lock()`` -- mirrors
        test_prune_deletes_only_the_set_it_derived_under_the_lock (#2003)."""
        from cw.dev_queue import crud

        real = crud._select_clear_candidates
        calls: list[int] = []

        def _spy(
            store: DevQueueStore,
            client: str,
            status: QueueItemStatus | None,
        ) -> list[TicketTask]:
            calls.append(1)
            return real(store, client, status)

        monkeypatch.setattr(crud, "_select_clear_candidates", _spy)
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="TKT-ONCE", client="genhealth")])
        )

        clear_tickets("genhealth")

        assert len(calls) == 1


# ---------------------------------------------------------------------------
# TestSelectClearableTickets
# ---------------------------------------------------------------------------


class TestSelectClearableTickets:
    """Tests for select_clearable_tickets() (GitHub #2003)."""

    def test_preview_does_not_mutate(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(ticket_id="TKT-A", client="genhealth"),
            TicketTask(ticket_id="TKT-B", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))

        selected = select_clearable_tickets("genhealth")

        assert {t.ticket_id for t in selected} == {"TKT-A", "TKT-B"}
        assert {t.ticket_id for t in load_dev_queue().tasks} == {"TKT-A", "TKT-B"}

    def test_preview_same_filter_as_clear(self, tmp_dev_queue: Path) -> None:
        """select_clearable_tickets and clear_tickets agree on the candidate
        set, including the default occupied-lane exclusion and the
        explicit-naming override."""
        tasks = [
            TicketTask(ticket_id="TKT-PEND", client="genhealth"),
            TicketTask(
                ticket_id="TKT-RUN", client="genhealth", status=QueueItemStatus.RUNNING
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))

        previewed = select_clearable_tickets("genhealth")
        removed = clear_tickets("genhealth")
        assert {t.ticket_id for t in previewed} == {t.ticket_id for t in removed}
        assert {t.ticket_id for t in previewed} == {"TKT-PEND"}

        # Explicit-naming override agrees too.
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="TKT-RUN2",
                        client="genhealth",
                        status=QueueItemStatus.RUNNING,
                    )
                ]
            )
        )
        previewed_running = select_clearable_tickets(
            "genhealth", status=QueueItemStatus.RUNNING
        )
        removed_running = clear_tickets("genhealth", status=QueueItemStatus.RUNNING)
        assert {t.ticket_id for t in previewed_running} == {
            t.ticket_id for t in removed_running
        }
        assert {t.ticket_id for t in previewed_running} == {"TKT-RUN2"}


# ---------------------------------------------------------------------------
# TestPruneTickets
# ---------------------------------------------------------------------------


def _aged_task(days: int, **overrides: object) -> TicketTask:
    """A ``_make_ticket_task`` whose age basis is *days* old (GitHub #382).

    Stamps both ``created_at`` and ``completed_at`` unless an override says
    otherwise, so the row's age is unambiguous regardless of which field the
    ``completed_at or created_at`` age basis lands on.
    """
    stamp = datetime.now(UTC) - timedelta(days=days)
    kwargs: dict[str, object] = {
        "client": "genhealth",
        "status": QueueItemStatus.COMPLETED,
        "created_at": stamp,
        "completed_at": stamp,
    }
    kwargs.update(overrides)
    return _make_ticket_task(**kwargs)


class TestPruneTickets:
    """Tests for prune_tickets() (GitHub #382)."""

    def test_prunes_completed_older_than_cutoff(self, tmp_dev_queue: Path) -> None:
        """Default 90-day cutoff removes the 100-day row, keeps the 10-day one."""
        old = _aged_task(100, ticket_id="TKT-OLD")
        recent = _aged_task(10, ticket_id="TKT-NEW")
        save_dev_queue(DevQueueStore(tasks=[old, recent]))

        removed = prune_tickets(
            frozenset([QueueItemStatus.COMPLETED]),
            DEFAULT_PRUNE_OLDER_THAN_DAYS,
            "genhealth",
        )

        assert [t.ticket_id for t in removed] == ["TKT-OLD"]
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-NEW"]

    def test_boundary_exactly_older_than_days_not_pruned(
        self, tmp_dev_queue: Path
    ) -> None:
        """Age comparison is strictly-older: exactly-N-days-old is kept."""
        with freeze_time("2026-08-24T12:00:00Z"):
            exact = _aged_task(30, ticket_id="TKT-EXACT")
            save_dev_queue(DevQueueStore(tasks=[exact]))

            removed = prune_tickets(
                frozenset([QueueItemStatus.COMPLETED]), 30, "genhealth"
            )

        assert removed == []
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-EXACT"]

    def test_cancelled_falls_back_to_created_at(self, tmp_dev_queue: Path) -> None:
        """A CANCELLED row always has completed_at=None, so created_at is the
        age basis (Touch-point Contract #2) -- old ones prune, recent don't."""
        old = _aged_task(
            100,
            ticket_id="TKT-CANC-OLD",
            status=QueueItemStatus.CANCELLED,
            completed_at=None,
        )
        recent = _aged_task(
            5,
            ticket_id="TKT-CANC-NEW",
            status=QueueItemStatus.CANCELLED,
            completed_at=None,
        )
        save_dev_queue(DevQueueStore(tasks=[old, recent]))

        removed = prune_tickets(frozenset([QueueItemStatus.CANCELLED]), 90, "genhealth")

        assert [t.ticket_id for t in removed] == ["TKT-CANC-OLD"]
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-CANC-NEW"]

    def test_completed_at_takes_precedence_over_created_at(
        self, tmp_dev_queue: Path
    ) -> None:
        """When both timestamps are present, completed_at wins -- not the
        older of the two, not created_at (GitHub #382, F2). A row with a very
        old created_at but a recent completed_at must be kept: a regression
        that swapped the `or` operands, or used min()/max() instead, would
        prune it by created_at and fail this assertion."""
        task = _aged_task(
            5,
            ticket_id="TKT-PREC",
            created_at=datetime.now(UTC) - timedelta(days=200),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        removed = prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 90, "genhealth")

        assert removed == []
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-PREC"]

    @pytest.fixture
    def occupied_lane_rows(self, tmp_dev_queue: Path) -> list[TicketTask]:
        """One very old row per OCCUPIED_LANE_STATUSES member, saved to disk."""
        tasks = [
            _aged_task(400, ticket_id=f"TKT-{status.value}", status=status)
            for status in sorted(OCCUPIED_LANE_STATUSES)
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        return tasks

    @pytest.mark.parametrize("status", sorted(OCCUPIED_LANE_STATUSES))
    def test_occupied_lane_status_refused_when_named(
        self, occupied_lane_rows: list[TicketTask], status: QueueItemStatus
    ) -> None:
        """Naming an OCCUPIED_LANE_STATUSES member is refused with no mutation."""
        with pytest.raises(CwError, match=status.value):
            prune_tickets(frozenset([status]), 1, "genhealth")

        assert len(load_dev_queue().tasks) == len(occupied_lane_rows)

    def test_default_status_set_leaves_occupied_lane_rows_untouched(
        self, occupied_lane_rows: list[TicketTask]
    ) -> None:
        """The default (COMPLETED-only) status set never sweeps up occupied-lane
        rows, however old they are."""
        default_set = frozenset([QueueItemStatus.COMPLETED])

        assert prune_tickets(default_set, 1, "genhealth") == []
        assert len(load_dev_queue().tasks) == len(occupied_lane_rows)

    def test_disallowed_status_raises_cw_error(self, tmp_dev_queue: Path) -> None:
        """A RUNNING status in the set aborts before any mutation."""
        task = _aged_task(400, ticket_id="TKT-RUN", status=QueueItemStatus.RUNNING)
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(CwError, match="never pruned"):
            prune_tickets(
                frozenset([QueueItemStatus.RUNNING, QueueItemStatus.COMPLETED]),
                1,
                "genhealth",
            )

        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-RUN"]

    def test_client_filter_scopes_to_one_client(self, tmp_dev_queue: Path) -> None:
        mine = _aged_task(100, ticket_id="TKT-MINE", client="genhealth")
        theirs = _aged_task(100, ticket_id="TKT-THEIRS", client="other")
        save_dev_queue(DevQueueStore(tasks=[mine, theirs]))

        removed = prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 90, "genhealth")

        assert [t.ticket_id for t in removed] == ["TKT-MINE"]
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-THEIRS"]

    def test_client_none_prunes_across_all_clients(self, tmp_dev_queue: Path) -> None:
        """all_clients=True must be passed explicitly -- a bare client=None is
        no longer a legal call (see the next test)."""
        mine = _aged_task(100, ticket_id="TKT-MINE", client="genhealth")
        theirs = _aged_task(100, ticket_id="TKT-THEIRS", client="other")
        save_dev_queue(DevQueueStore(tasks=[mine, theirs]))

        removed = prune_tickets(
            frozenset([QueueItemStatus.COMPLETED]), 90, None, all_clients=True
        )

        assert {t.ticket_id for t in removed} == {"TKT-MINE", "TKT-THEIRS"}
        assert load_dev_queue().tasks == []

    def test_client_none_without_all_clients_raises_cw_error(
        self, tmp_dev_queue: Path
    ) -> None:
        """Defense-in-depth mirror of the CLI's required-client gate."""
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="TKT-X")]))

        with pytest.raises(CwError, match="Must specify a client"):
            prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 90, None)

        assert len(load_dev_queue().tasks) == 1

    def test_client_and_all_clients_together_raises_cw_error(
        self, tmp_dev_queue: Path
    ) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="TKT-X")]))

        with pytest.raises(CwError, match="mutually exclusive"):
            prune_tickets(
                frozenset([QueueItemStatus.COMPLETED]),
                90,
                "genhealth",
                all_clients=True,
            )

        assert len(load_dev_queue().tasks) == 1

    def test_pending_prunable_with_status_pending_and_client(
        self, tmp_dev_queue: Path
    ) -> None:
        """The PENDING carve-out: named explicitly + a single client."""
        pending = _aged_task(
            100,
            ticket_id="TKT-PEND",
            status=QueueItemStatus.PENDING,
            completed_at=None,
        )
        save_dev_queue(DevQueueStore(tasks=[pending]))

        removed = prune_tickets(frozenset([QueueItemStatus.PENDING]), 90, "genhealth")

        assert [t.ticket_id for t in removed] == ["TKT-PEND"]
        assert load_dev_queue().tasks == []

    def test_pending_excluded_by_default_status(self, tmp_dev_queue: Path) -> None:
        """PENDING is opt-in by literal flag only -- never by the default set."""
        pending = _aged_task(
            400,
            ticket_id="TKT-PEND",
            status=QueueItemStatus.PENDING,
            completed_at=None,
        )
        save_dev_queue(DevQueueStore(tasks=[pending]))

        removed = prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 1, "genhealth")

        assert removed == []
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["TKT-PEND"]

    def test_pending_with_all_clients_raises_cw_error(
        self, tmp_dev_queue: Path
    ) -> None:
        """PENDING + all_clients is refused even though all_clients alone is
        an otherwise-valid tenancy selector."""
        pending = _aged_task(
            100,
            ticket_id="TKT-PEND",
            status=QueueItemStatus.PENDING,
            completed_at=None,
        )
        save_dev_queue(DevQueueStore(tasks=[pending]))

        with pytest.raises(CwError, match="incompatible"):
            prune_tickets(
                frozenset([QueueItemStatus.PENDING]), 90, None, all_clients=True
            )

        assert len(load_dev_queue().tasks) == 1

    def test_returns_removed_tasks_not_count(self, tmp_dev_queue: Path) -> None:
        old = _aged_task(100, ticket_id="TKT-OLD")
        save_dev_queue(DevQueueStore(tasks=[old]))

        removed = prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 90, "genhealth")

        assert isinstance(removed, list)
        assert all(isinstance(t, TicketTask) for t in removed)
        assert [t.ticket_id for t in removed] == ["TKT-OLD"]

    def test_emits_task_deleted_operator_prune_per_task(
        self,
        tmp_dev_queue: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """prune_tickets emits one task.deleted (reason=operator_prune) per row."""
        events = capture_events("cw.dev_queue.crud", OrchestratorEventType.TASK_DELETED)
        tasks = [
            _aged_task(100, ticket_id="TKT-P1"),
            _aged_task(100, ticket_id="TKT-P2"),
            _aged_task(1, ticket_id="TKT-P3"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))

        prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 90, "genhealth")

        assert len(events) == 2
        assert {p["ticket_id"] for _, p, _ in events} == {"TKT-P1", "TKT-P2"}
        assert all(p["reason"] == "operator_prune" for _, p, _ in events)
        assert {corr for _, _, corr in events} == {"TKT-P1", "TKT-P2"}

    def test_negative_older_than_raises_cw_error(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="TKT-X")]))

        with pytest.raises(CwError, match="must be >= 0"):
            prune_tickets(frozenset([QueueItemStatus.COMPLETED]), -1, "genhealth")

        assert len(load_dev_queue().tasks) == 1

    def test_prune_deletes_only_the_set_it_derived_under_the_lock(
        self,
        tmp_dev_queue: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The removed/reported set equals the deleted set, and nothing that
        appears after the single in-lock read is swept up (#382 Q3, #2003).

        A row injected right after the first ``load_dev_queue`` stands in for
        what a second candidate derivation would observe. It must be absent
        from the returned set and from the ``task.deleted`` events.
        """
        from cw.dev_queue import crud

        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _aged_task(100, ticket_id="TKT-OLD"),
                    _aged_task(1, ticket_id="TKT-NEW"),
                ]
            )
        )
        events = capture_events("cw.dev_queue.crud", OrchestratorEventType.TASK_DELETED)
        real_load = load_dev_queue
        injected: list[str] = []

        def _load_then_race() -> DevQueueStore:
            store = real_load()
            if not injected:
                injected.append("TKT-LATE")
                racing = real_load()
                racing.tasks.append(_aged_task(100, ticket_id="TKT-LATE"))
                save_dev_queue(racing)
            return store

        monkeypatch.setattr(crud, "load_dev_queue", _load_then_race)

        removed = prune_tickets(frozenset([QueueItemStatus.COMPLETED]), 90, "genhealth")

        assert [t.ticket_id for t in removed] == ["TKT-OLD"]
        assert [p["ticket_id"] for _, p, _ in events] == ["TKT-OLD"]
        on_disk = {t.ticket_id for t in load_dev_queue().tasks}
        assert "TKT-OLD" not in on_disk
        assert "TKT-NEW" in on_disk


# ---------------------------------------------------------------------------
# TestSelectPrunableTickets
# ---------------------------------------------------------------------------


class TestSelectPrunableTickets:
    """Tests for select_prunable_tickets() (GitHub #382)."""

    def test_preview_does_not_mutate(self, tmp_dev_queue: Path) -> None:
        tasks = [
            _aged_task(100, ticket_id="TKT-OLD"),
            _aged_task(1, ticket_id="TKT-NEW"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))

        selected = select_prunable_tickets(
            frozenset([QueueItemStatus.COMPLETED]), 90, "genhealth"
        )

        assert [t.ticket_id for t in selected] == ["TKT-OLD"]
        assert {t.ticket_id for t in load_dev_queue().tasks} == {"TKT-OLD", "TKT-NEW"}

    def test_preview_same_filter_as_prune(self, tmp_dev_queue: Path) -> None:
        """Both functions route through the same private filter, so their
        selections -- including the PENDING carve-out -- cannot disagree."""
        statuses = frozenset([QueueItemStatus.COMPLETED, QueueItemStatus.PENDING])
        tasks = [
            _aged_task(100, ticket_id="TKT-DONE"),
            _aged_task(
                100,
                ticket_id="TKT-PEND",
                status=QueueItemStatus.PENDING,
                completed_at=None,
            ),
            _aged_task(1, ticket_id="TKT-NEW"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))

        previewed = select_prunable_tickets(statuses, 90, "genhealth")
        removed = prune_tickets(statuses, 90, "genhealth")

        assert {t.ticket_id for t in previewed} == {t.ticket_id for t in removed}
        assert {t.ticket_id for t in previewed} == {"TKT-DONE", "TKT-PEND"}


# ---------------------------------------------------------------------------
# TestCLIDevQueueRemove
# ---------------------------------------------------------------------------


class TestCLIDevQueueRemove:
    def test_remove_happy_path(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(ticket_id="CLI-R1", client="genhealth")
        save_dev_queue(DevQueueStore(tasks=[task]))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "remove", "CLI-R1", "--client", "genhealth"]
        )
        assert result.exit_code == 0, result.output
        assert "Removed CLI-R1" in result.output
        store = load_dev_queue()
        assert len(store.tasks) == 0

    def test_remove_zero_match_errors(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "remove", "CLI-MISS", "--client", "genhealth"]
        )
        assert result.exit_code != 0
        assert "No dev-queue task found" in result.output

    def test_remove_multi_match_without_all_errors(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(ticket_id="CLI-DUP", client="genhealth"),
            TicketTask(ticket_id="CLI-DUP", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "remove", "CLI-DUP", "--client", "genhealth"]
        )
        assert result.exit_code != 0
        assert "Multiple dev-queue tasks" in result.output

    def test_remove_with_all_flag(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(ticket_id="CLI-DUP", client="genhealth"),
            TicketTask(ticket_id="CLI-DUP", client="genhealth"),
            TicketTask(ticket_id="CLI-KEEP", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "remove", "CLI-DUP", "--client", "genhealth", "--all"]
        )
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].ticket_id == "CLI-KEEP"

    def test_remove_with_status_flag_narrows_multi_match(
        self, tmp_dev_queue: Path
    ) -> None:
        """GitHub #2100: --status removes a filtered single match, no --all."""
        tasks = [
            TicketTask(
                ticket_id="CLI-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="terminal_sibling",
            ),
            TicketTask(
                ticket_id="CLI-SIB",
                client="genhealth",
                status=QueueItemStatus.COMPLETED,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "remove",
                "CLI-SIB",
                "--client",
                "genhealth",
                "--status",
                "blocked_on_user",
            ],
        )
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].status == QueueItemStatus.COMPLETED

    def test_remove_with_disposition_flag_narrows_multi_match(
        self, tmp_dev_queue: Path
    ) -> None:
        """GitHub #2100: --disposition removes a filtered single match."""
        tasks = [
            TicketTask(
                ticket_id="CLI-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="terminal_sibling",
            ),
            TicketTask(
                ticket_id="CLI-SIB",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="awaiting_operator",
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "remove",
                "CLI-SIB",
                "--client",
                "genhealth",
                "--disposition",
                "terminal_sibling",
            ],
        )
        assert result.exit_code == 0, result.output
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].disposition == "awaiting_operator"

    @staticmethod
    def _remove(*extra: str) -> Result:
        return CliRunner().invoke(
            main, ["dev-queue", "remove", "CLI-R2", "--client", "genhealth", *extra]
        )

    def test_remove_warns_when_row_holds_constraints(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="CLI-R2",
            client="genhealth",
            operator_constraints=make_constraints(1),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        result = self._remove()
        assert result.exit_code == 0, result.output
        assert load_dev_queue().tasks == []
        assert result.stdout == "Removed CLI-R2 from genhealth dev-queue.\n"
        assert result.stderr == (
            "warning: removal of CLI-R2 (genhealth) discarded 1 operator constraint,"
            " priority 0, attempt counts (attempts 0, unproductive 0, regress 0),"
            " stage high-water unset, plan approval (not approved). Operator"
            " constraints cannot be re-entered as recorded (each carries an actor,"
            " round and kind).\n"
        )

    def test_remove_warning_plural_form(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="CLI-R2",
            client="genhealth",
            operator_constraints=make_constraints(5),
            operator_resolutions=make_resolutions([10, 10]),
            priority=7,
            attempts=3,
            stage=Stage.IMPL,
            stage_high_water=Stage.IMPL,
            plan_approved_at=datetime(2026, 10, 1, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        result = self._remove()
        assert result.exit_code == 0, result.output
        assert result.stderr == (
            "warning: removal of CLI-R2 (genhealth) discarded 5 operator constraints,"
            " 2 operator resolutions, priority 7, attempt counts (attempts 3,"
            " unproductive 0, regress 0), stage high-water impl, plan approval and"
            " scope grants. Operator constraints cannot be re-entered as recorded"
            " (each carries an actor, round and kind).\n"
        )

    def test_remove_without_constraints_prints_no_warning(
        self, tmp_dev_queue: Path
    ) -> None:
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="CLI-R2", client="genhealth")])
        )
        result = self._remove()
        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        assert result.stdout == "Removed CLI-R2 from genhealth dev-queue.\n"

    def test_remove_all_warns_per_row_with_constraints(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(
                ticket_id="CLI-R2",
                client="genhealth",
                operator_constraints=make_constraints(n),
            )
            for n in (1, 0, 2)
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        result = self._remove("--all")
        assert result.exit_code == 0, result.output
        assert load_dev_queue().tasks == []
        warnings = result.stderr.splitlines()
        assert len(warnings) == 2
        assert warnings[0].startswith(
            "warning: removal of CLI-R2 (genhealth) discarded 1 operator constraint,"
        )
        assert warnings[1].startswith(
            "warning: removal of CLI-R2 (genhealth) discarded 2 operator constraints,"
        )

    def test_remove_multi_match_error_mentions_selectors(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(ticket_id="CLI-DUP", client="genhealth"),
            TicketTask(ticket_id="CLI-DUP", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "remove", "CLI-DUP", "--client", "genhealth"]
        )
        assert result.exit_code != 0
        assert "--status/--disposition" in result.output


# ---------------------------------------------------------------------------
# TestCLIDevQueueClear
# ---------------------------------------------------------------------------


class TestCLIDevQueueClear:
    def test_clear_all_for_client(self, tmp_dev_queue: Path) -> None:
        """No occupied-lane rows here, so --confirm with no --status clears
        both PENDING rows for the client."""
        tasks = [
            TicketTask(ticket_id="CLI-A", client="genhealth"),
            TicketTask(ticket_id="CLI-B", client="genhealth"),
            TicketTask(ticket_id="CLI-C", client="other"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "clear", "--client", "genhealth", "--confirm"]
        )
        assert result.exit_code == 0, result.output
        assert "Cleared 2" in result.output
        store = load_dev_queue()
        assert len(store.tasks) == 1
        assert store.tasks[0].client == "other"

    def test_clear_with_status_filter(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(
                ticket_id="CLI-P", client="genhealth", status=QueueItemStatus.PENDING
            ),
            TicketTask(
                ticket_id="CLI-R", client="genhealth", status=QueueItemStatus.RUNNING
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "clear",
                "--client",
                "genhealth",
                "--status",
                "pending",
                "--confirm",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Cleared 1" in result.output
        store = load_dev_queue()
        ticket_ids = [t.ticket_id for t in store.tasks]
        assert "CLI-P" not in ticket_ids
        assert "CLI-R" in ticket_ids

    def test_clear_invalid_status_choice_errors(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "clear",
                "--client",
                "genhealth",
                "--status",
                "bogus",
            ],
        )
        assert result.exit_code != 0
        assert "Invalid value" in result.output or "invalid choice" in result.output

    def test_default_invocation_previews_only(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="CLI-DEF", client="genhealth")])
        )
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "clear", "--client", "genhealth"])

        assert result.exit_code == 0, result.output
        assert "CLI-DEF" in result.output
        assert "would be cleared" in result.output
        assert "--confirm" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_dry_run_flag_previews_only(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="CLI-DR", client="genhealth")])
        )
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "clear", "--client", "genhealth", "--dry-run"]
        )

        assert result.exit_code == 0, result.output
        assert "dry-run" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_dry_run_and_confirm_together_previews_only(
        self, tmp_dev_queue: Path
    ) -> None:
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="CLI-DRC", client="genhealth")])
        )
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "clear",
                "--client",
                "genhealth",
                "--dry-run",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "dry-run" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_confirm_actually_clears_default_excludes_occupied_lane(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(ticket_id="CLI-PEND", client="genhealth"),
            TicketTask(
                ticket_id="CLI-RUN", client="genhealth", status=QueueItemStatus.RUNNING
            ),
            TicketTask(
                ticket_id="CLI-BLK",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "clear", "--client", "genhealth", "--confirm"]
        )

        assert result.exit_code == 0, result.output
        assert "Cleared 1" in result.output
        remaining_ids = {t.ticket_id for t in load_dev_queue().tasks}
        assert remaining_ids == {"CLI-RUN", "CLI-BLK"}

    def test_confirm_with_explicit_status_running_clears_it(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(
                ticket_id="CLI-RUN2", client="genhealth", status=QueueItemStatus.RUNNING
            ),
            TicketTask(ticket_id="CLI-PEND2", client="genhealth"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "clear",
                "--client",
                "genhealth",
                "--status",
                "running",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Cleared 1" in result.output
        remaining_ids = {t.ticket_id for t in load_dev_queue().tasks}
        assert remaining_ids == {"CLI-PEND2"}

    def test_confirm_with_explicit_status_blocked_on_user_clears_it(
        self, tmp_dev_queue: Path
    ) -> None:
        tasks = [
            TicketTask(
                ticket_id="CLI-BLK2",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "clear",
                "--client",
                "genhealth",
                "--status",
                "blocked_on_user",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Cleared 1" in result.output
        assert load_dev_queue().tasks == []

    def test_nothing_to_clear_message(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "clear", "--client", "genhealth"])

        assert result.exit_code == 0, result.output
        assert "Nothing to clear." in result.output
        assert load_dev_queue().tasks == []

    def test_confirm_flag_never_calls_select_clearable_tickets(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The --confirm branch performs exactly one library call
        (clear_tickets), never a preceding unlocked preview -- mirrors
        test_confirm_flag_never_calls_select_prunable_tickets (#2003)."""

        def _boom(*_args: object, **_kwargs: object) -> list[TicketTask]:
            msg = "select_clearable_tickets must not run on the --confirm path"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.cli.dev_queue.prune.select_clearable_tickets", _boom)
        save_dev_queue(
            DevQueueStore(tasks=[TicketTask(ticket_id="CLI-ONE", client="genhealth")])
        )
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "clear", "--client", "genhealth", "--confirm"]
        )

        assert result.exit_code == 0, result.output
        assert load_dev_queue().tasks == []

    def test_help_text_states_destructive_and_no_confirm_by_default(
        self, tmp_dev_queue: Path
    ) -> None:
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "clear", "--help"])

        assert result.exit_code == 0, result.output
        assert "destructive" in result.output
        assert "previews by default" in result.output
        assert "--confirm" in result.output
        assert "RUNNING" in result.output
        assert "BLOCKED_ON_USER" in result.output

    def test_status_option_help_warns_on_running_and_blocked_on_user(
        self, tmp_dev_queue: Path
    ) -> None:
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "clear", "--help"])

        assert result.exit_code == 0, result.output
        assert "RUNNING" in result.output
        assert "BLOCKED_ON_USER" in result.output
        assert "AWAITING_OPERATOR_SIGNOFF" in result.output


# ---------------------------------------------------------------------------
# TestCLIDevQueuePrune
# ---------------------------------------------------------------------------


class TestCLIDevQueuePrune:
    """Tests for `cw dev-queue prune` (GitHub #382)."""

    def test_default_invocation_previews_only(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="CLI-PR1")]))
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "prune", "--client", "genhealth"])

        assert result.exit_code == 0, result.output
        assert "CLI-PR1" in result.output
        assert "would be pruned" in result.output
        assert "--confirm" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_dry_run_flag_previews_only(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="CLI-PR2")]))
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "prune", "--client", "genhealth", "--dry-run"]
        )

        assert result.exit_code == 0, result.output
        assert "dry-run" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_dry_run_and_confirm_together_previews_only(
        self, tmp_dev_queue: Path
    ) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="CLI-PR3")]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "prune",
                "--client",
                "genhealth",
                "--dry-run",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "dry-run" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_confirm_flag_actually_prunes(self, tmp_dev_queue: Path) -> None:
        tasks = [
            _aged_task(100, ticket_id="CLI-PR4"),
            _aged_task(1, ticket_id="CLI-KEEP"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "prune", "--client", "genhealth", "--confirm"]
        )

        assert result.exit_code == 0, result.output
        assert "Pruned 1 dev-queue task(s)." in result.output
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["CLI-KEEP"]

    def test_status_pending_with_client_and_confirm_prunes(
        self, tmp_dev_queue: Path
    ) -> None:
        pending = _aged_task(
            100,
            ticket_id="CLI-PEND",
            status=QueueItemStatus.PENDING,
            completed_at=None,
        )
        save_dev_queue(DevQueueStore(tasks=[pending]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "prune",
                "--client",
                "genhealth",
                "--status",
                "pending",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Pruned 1 dev-queue task(s)." in result.output
        assert load_dev_queue().tasks == []

    def test_all_clients_and_status_pending_mutually_exclusive(
        self, tmp_dev_queue: Path
    ) -> None:
        """The gate fires on the read path too -- no --confirm needed."""
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            ["dev-queue", "prune", "--all-clients", "--status", "pending"],
        )

        assert result.exit_code != 0
        assert "incompatible" in result.output

    def test_status_comma_list_multiple_statuses(self, tmp_dev_queue: Path) -> None:
        tasks = [
            _aged_task(100, ticket_id="CLI-DONE"),
            _aged_task(100, ticket_id="CLI-FAIL", status=QueueItemStatus.FAILED),
            _aged_task(
                100,
                ticket_id="CLI-CANC",
                status=QueueItemStatus.CANCELLED,
                completed_at=None,
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "prune",
                "--client",
                "genhealth",
                "--status",
                "completed,failed",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Pruned 2 dev-queue task(s)." in result.output
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["CLI-CANC"]

    def test_status_invalid_enum_value_errors(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            ["dev-queue", "prune", "--client", "genhealth", "--status", "bogus"],
        )

        assert result.exit_code != 0
        assert "bogus" in result.output

    def test_status_empty_after_parse_errors(self, tmp_dev_queue: Path) -> None:
        """A --status that parses to no statuses at all is rejected rather than
        silently selecting nothing (or, worse, everything)."""
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="CLI-EMPTY")]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "prune",
                "--client",
                "genhealth",
                "--status",
                ",",
                "--confirm",
            ],
        )

        assert result.exit_code != 0
        assert "must name at least one status" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_all_clients_flag_scopes_across_clients(self, tmp_dev_queue: Path) -> None:
        tasks = [
            _aged_task(100, ticket_id="CLI-A", client="genhealth"),
            _aged_task(100, ticket_id="CLI-B", client="other"),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "prune", "--all-clients", "--confirm"]
        )

        assert result.exit_code == 0, result.output
        assert "Pruned 2 dev-queue task(s)." in result.output
        assert load_dev_queue().tasks == []

    def test_client_missing_and_all_clients_missing_errors(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate surfaces before any library call runs."""

        def _boom(*_args: object, **_kwargs: object) -> list[TicketTask]:
            msg = "library must not be reached"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.cli.dev_queue.prune.select_prunable_tickets", _boom)
        monkeypatch.setattr("cw.cli.dev_queue.prune.prune_tickets", _boom)
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "prune"])

        assert result.exit_code != 0
        assert "Must pass either --client or --all-clients." in result.output

    def test_client_and_all_clients_together_errors_cli(
        self, tmp_dev_queue: Path
    ) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            ["dev-queue", "prune", "--client", "genhealth", "--all-clients"],
        )

        assert result.exit_code != 0
        assert "mutually exclusive" in result.output

    def test_older_than_override(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(20, ticket_id="CLI-20D")]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "prune",
                "--client",
                "genhealth",
                "--older-than",
                "10",
                "--confirm",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Pruned 1 dev-queue task(s)." in result.output
        assert load_dev_queue().tasks == []

    @pytest.mark.parametrize(
        "extra_flags",
        [[], ["--confirm"]],
        ids=["preview", "confirm"],
    )
    def test_negative_older_than_errors_cli(
        self, tmp_dev_queue: Path, extra_flags: list[str]
    ) -> None:
        """A negative --older-than surfaces as a CLI error on both the preview
        path (select_prunable_tickets) and the --confirm path (prune_tickets),
        and deletes nothing."""
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="CLI-NEG")]))
        runner = CliRunner()

        result = runner.invoke(
            main,
            [
                "dev-queue",
                "prune",
                "--client",
                "genhealth",
                "--older-than",
                "-1",
                *extra_flags,
            ],
        )

        assert result.exit_code != 0
        assert "--older-than must be >= 0" in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_nothing_to_prune_message(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[_aged_task(1, ticket_id="CLI-FRESH")]))
        runner = CliRunner()

        result = runner.invoke(main, ["dev-queue", "prune", "--client", "genhealth"])

        assert result.exit_code == 0, result.output
        assert "Nothing to prune." in result.output
        assert len(load_dev_queue().tasks) == 1

    def test_confirm_flag_never_calls_select_prunable_tickets(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The --confirm branch performs exactly one library call
        (prune_tickets), never a preceding unlocked preview (#382 Q3)."""

        def _boom(*_args: object, **_kwargs: object) -> list[TicketTask]:
            msg = "select_prunable_tickets must not run on the --confirm path"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.cli.dev_queue.prune.select_prunable_tickets", _boom)
        save_dev_queue(DevQueueStore(tasks=[_aged_task(100, ticket_id="CLI-ONE")]))
        runner = CliRunner()

        result = runner.invoke(
            main, ["dev-queue", "prune", "--client", "genhealth", "--confirm"]
        )

        assert result.exit_code == 0, result.output
        assert load_dev_queue().tasks == []


# ---------------------------------------------------------------------------
# TestCancelTicket
# ---------------------------------------------------------------------------


class TestCancelTicket:
    def test_cancelled_rearm_owed_row_pages_once_and_keeps_marker(
        self,
        tmp_dev_queue: Path,
        capture_events: Any,
    ) -> None:
        owed_at = datetime.now(UTC) - timedelta(minutes=5)
        task = TicketTask(
            ticket_id="TKT-REARM",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            pr_url="https://github.com/acme/widgets/pull/17",
            auto_merge_rearm_owed_at=owed_at,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        attention = capture_events(
            "cw.dev_queue.rearm_owed", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        cancel_ticket("TKT-REARM", "genhealth")
        cancel_ticket("TKT-REARM", "genhealth")

        assert len(attention) == 1
        assert attention[0][1]["reason"] == "cancelled"
        row = load_dev_queue().tasks[0]
        assert row.status is QueueItemStatus.CANCELLED
        assert row.auto_merge_rearm_owed_at == owed_at
        assert row.auto_merge_rearm_attention_at is not None

    def test_cancelled_row_without_rearm_marker_is_unchanged(
        self,
        tmp_dev_queue: Path,
        capture_events: Any,
    ) -> None:
        task = TicketTask(
            ticket_id="TKT-NO-REARM",
            client="genhealth",
            status=QueueItemStatus.PENDING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        attention = capture_events(
            "cw.dev_queue.rearm_owed", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        cancel_ticket("TKT-NO-REARM", "genhealth")

        assert attention == []
        row = load_dev_queue().tasks[0]
        assert row.auto_merge_rearm_owed_at is None
        assert row.auto_merge_rearm_attention_at is None

    def test_cancel_pending_task_marks_cancelled(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="TKT-C1", client="genhealth", status=QueueItemStatus.PENDING
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cancel_ticket("TKT-C1", "genhealth")
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TKT-C1")
        assert t.status == QueueItemStatus.CANCELLED
        assert t.session_id is None

    def test_cancel_running_task_marks_cancelled(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="TKT-C2",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-abc",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cleared = cancel_ticket("TKT-C2", "genhealth")
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TKT-C2")
        assert t.status == QueueItemStatus.CANCELLED
        assert t.session_id is None
        # cancel_ticket returns the cleared session_ids atomically
        assert cleared == ["sess-abc"]

    def test_cancel_returns_cleared_session_id(self, tmp_dev_queue: Path) -> None:
        """cancel_ticket returns the cleared session_id list atomically."""
        task = TicketTask(
            ticket_id="TKT-RET",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-xyz",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cleared = cancel_ticket("TKT-RET", "genhealth")
        assert cleared == ["sess-xyz"]

    def test_cancel_pending_task_returns_none_session_id(
        self, tmp_dev_queue: Path
    ) -> None:
        """PENDING tasks have session_id=None; cancel_ticket returns [None]."""
        task = TicketTask(
            ticket_id="TKT-PRET",
            client="genhealth",
            status=QueueItemStatus.PENDING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cleared = cancel_ticket("TKT-PRET", "genhealth")
        assert cleared == [None]

    def test_cancel_clears_escalation_fields(self, tmp_dev_queue: Path) -> None:
        """cancel_ticket clears escalation_parked_at/fired_at (#1015, Q5)."""
        task = TicketTask(
            ticket_id="TKT-ESC",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            escalation_parked_at=datetime.now(UTC),
            escalation_fired_at=datetime.now(UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cancel_ticket("TKT-ESC", "genhealth")
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TKT-ESC")
        assert t.escalation_parked_at is None
        assert t.escalation_fired_at is None

    def test_cancel_clears_gate_recipe_failed_latch(self, tmp_dev_queue: Path) -> None:
        """cancel_ticket clears gate_recipe_failed_at (#1065, RFC 0009) — the
        same unconditional-clear treatment as the escalation latch above."""
        task = TicketTask(
            ticket_id="TKT-GRF",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            gate_recipe_failed_at=datetime.now(UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cancel_ticket("TKT-GRF", "genhealth")
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TKT-GRF")
        assert t.gate_recipe_failed_at is None

    def test_cancel_clears_attention_digest_buffer_marker(
        self, tmp_dev_queue: Path
    ) -> None:
        """cancel_ticket clears attention_digest_buffered_at (#1162, RFC 0011
        A6) -- same unconditional-clear treatment as the escalation and
        gate-recipe-failure latches above; this is what lets
        cw.cw_operator_events._peek_flushable_digest re-derive live held
        state (R9) for free instead of replaying stored events."""
        task = TicketTask(
            ticket_id="TKT-DIGEST",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            attention_digest_buffered_at=datetime.now(UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cancel_ticket("TKT-DIGEST", "genhealth")
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TKT-DIGEST")
        assert t.attention_digest_buffered_at is None

    def test_cancel_already_cancelled_returns_empty_list(
        self, tmp_dev_queue: Path
    ) -> None:
        """Already-CANCELLED tasks are skipped; cancel_ticket returns []."""
        task = TicketTask(
            ticket_id="TKT-ARET",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cleared = cancel_ticket("TKT-ARET", "genhealth")
        assert cleared == []

    def test_cancel_nonexistent_raises_cwerror(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        pattern = "No dev-queue task found for ticket 'TKT-MISS' in client 'genhealth'"
        with pytest.raises(CwError, match=pattern):
            cancel_ticket("TKT-MISS", "genhealth")

    def test_cancel_already_cancelled_is_idempotent(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="TKT-C3",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        # Should not raise
        cancel_ticket("TKT-C3", "genhealth")
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "TKT-C3")
        assert t.status == QueueItemStatus.CANCELLED

    def test_cancel_does_not_affect_other_client(self, tmp_dev_queue: Path) -> None:
        tasks = [
            TicketTask(
                ticket_id="TKT-X", client="genhealth", status=QueueItemStatus.PENDING
            ),
            TicketTask(
                ticket_id="TKT-X", client="other-client", status=QueueItemStatus.PENDING
            ),
        ]
        save_dev_queue(DevQueueStore(tasks=tasks))
        cancel_ticket("TKT-X", "genhealth")
        store = load_dev_queue()
        gh_task = next(t for t in store.tasks if t.client == "genhealth")
        other_task = next(t for t in store.tasks if t.client == "other-client")
        assert gh_task.status == QueueItemStatus.CANCELLED
        assert other_task.status == QueueItemStatus.PENDING


# ---------------------------------------------------------------------------
# TestCancelTaskForSession
# ---------------------------------------------------------------------------


class TestCancelTaskForSession:
    def test_cancels_running_task_by_session_id(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="SID-1",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-001",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        result = cancel_task_for_session("sess-001")
        assert result is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "SID-1")
        assert t.status == QueueItemStatus.CANCELLED
        assert t.session_id is None

    def test_returns_false_when_no_match(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        result = cancel_task_for_session("nonexistent-sess")
        assert result is False

    def test_ignores_non_running_task(self, tmp_dev_queue: Path) -> None:
        """Only RUNNING tasks are cancelled; PENDING/COMPLETED are ignored."""
        task = TicketTask(
            ticket_id="SID-2",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            session_id="sess-002",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        result = cancel_task_for_session("sess-002")
        assert result is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "SID-2")
        assert t.status == QueueItemStatus.PENDING


# ---------------------------------------------------------------------------
# TestCLIDevQueueCancel
# ---------------------------------------------------------------------------


class TestCLIDevQueueCancel:
    def test_cancel_pending_task_via_cli(self, tmp_dev_queue: Path) -> None:
        task = TicketTask(
            ticket_id="CLI-C1", client="genhealth", status=QueueItemStatus.PENDING
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "cancel", "CLI-C1", "--client", "genhealth"]
        )
        assert result.exit_code == 0, result.output
        assert "Cancelled CLI-C1" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "CLI-C1")
        assert t.status == QueueItemStatus.CANCELLED

    def test_cancel_nonexistent_errors(self, tmp_dev_queue: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "cancel", "CLI-MISS", "--client", "genhealth"]
        )
        assert result.exit_code != 0
        assert "No dev-queue task found" in result.output


class TestMigrateDevQueue:
    def test_v1_to_v2_fills_total_cost_usd(self) -> None:
        """migrate_dev_queue fills total_cost_usd on tasks missing it."""
        raw = {
            "schema_version": 1,
            "tasks": [
                {
                    "ticket_id": "GEN-1",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["total_cost_usd"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_v2_total_cost_preserved_idempotently(self) -> None:
        """Existing total_cost_usd values survive a second migration pass."""
        raw = {
            "schema_version": 2,
            "tasks": [
                {
                    "ticket_id": "GEN-2",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": 2.5,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["total_cost_usd"] == 2.5

    def test_load_dev_queue_migrates_v1_file(self, tmp_config_dir: Path) -> None:
        """load_dev_queue applies migration when loading a v1 file from disk."""
        import json

        from cw.config import dev_queue_file

        v1_data = {
            "schema_version": 1,
            "tasks": [
                {
                    "ticket_id": "GEN-3",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v1_data))
        store = load_dev_queue()
        assert store.tasks[0].total_cost_usd is None
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION

    def test_migrate_dev_queue_no_tasks(self) -> None:
        """migrate_dev_queue handles missing tasks key without crashing."""
        raw: dict[str, object] = {"schema_version": 1}
        migrated = migrate_dev_queue(raw)
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_v2_to_v3_fills_lane_default(self) -> None:
        """migrate_dev_queue fills lane on tasks missing it."""
        raw: dict[str, object] = {
            "schema_version": 2,
            "tasks": [
                {
                    "ticket_id": "GEN-10",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["lane"] == DEFAULT_LANE
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_v3_lane_preserved_idempotently(self) -> None:
        """Existing lane values survive a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 3,
            "tasks": [
                {
                    "ticket_id": "GEN-11",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": "custom-lane",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["lane"] == "custom-lane"

    def test_v3_to_v4_fills_task_stage_default(self) -> None:
        """migrate_dev_queue fills stage=DEFAULT_STAGE on tasks missing the key."""
        raw: dict[str, object] = {
            "schema_version": 3,
            "tasks": [
                {
                    "ticket_id": "GEN-20",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stage"] == DEFAULT_STAGE.value
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_v3_to_v4_fills_task_stage_base_ref_default(self) -> None:
        """migrate_dev_queue fills stage_base_ref=None on tasks missing the key."""
        raw: dict[str, object] = {
            "schema_version": 3,
            "tasks": [
                {
                    "ticket_id": "GEN-21",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stage_base_ref"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_v4_task_stage_preserved_idempotently(self) -> None:
        """Existing stage values survive a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 4,
            "tasks": [
                {
                    "ticket_id": "GEN-22",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                    "stage": Stage.IMPL.value,
                    "stage_base_ref": "abc1234",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stage"] == Stage.IMPL.value
        assert migrated["tasks"][0]["stage_base_ref"] == "abc1234"

    def test_v4_to_v5_fills_disposition_default(self) -> None:
        """migrate_dev_queue fills disposition=None on tasks missing the key."""
        raw: dict[str, object] = {
            "schema_version": 4,
            "tasks": [
                {
                    "ticket_id": "GEN-30",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                    "stage": DEFAULT_STAGE.value,
                    "stage_base_ref": None,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["disposition"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_v4_to_v5_fills_pr_url_default(self) -> None:
        """migrate_dev_queue fills pr_url=None on tasks missing the key."""
        raw: dict[str, object] = {
            "schema_version": 4,
            "tasks": [
                {
                    "ticket_id": "GEN-31",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                    "stage": DEFAULT_STAGE.value,
                    "stage_base_ref": None,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["pr_url"] is None

    def test_v4_to_v5_fills_completed_at_default(self) -> None:
        """migrate_dev_queue fills completed_at=None on tasks missing the key."""
        raw: dict[str, object] = {
            "schema_version": 4,
            "tasks": [
                {
                    "ticket_id": "GEN-32",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                    "stage": DEFAULT_STAGE.value,
                    "stage_base_ref": None,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["completed_at"] is None

    def test_v5_disposition_preserved_idempotently(self) -> None:
        """Existing disposition values survive a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 5,
            "tasks": [
                {
                    "ticket_id": "GEN-33",
                    "client": "test-client",
                    "priority": 0,
                    "status": "completed",
                    "total_cost_usd": None,
                    "lane": DEFAULT_LANE,
                    "stage": DEFAULT_STAGE.value,
                    "stage_base_ref": None,
                    "disposition": "shipped",
                    "pr_url": "https://github.com/foo/bar/pull/1",
                    "completed_at": "2026-06-23T10:00:00+00:00",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["disposition"] == "shipped"
        assert migrated["tasks"][0]["pr_url"] == "https://github.com/foo/bar/pull/1"

    def test_v7_to_v8_fills_pr_state_default(self) -> None:
        """migrate_dev_queue fills pr_state=None on tasks missing the key (v8)."""
        raw: dict[str, object] = {
            "schema_version": 7,
            "tasks": [
                {
                    "ticket_id": "GEN-40",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["pr_state"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v8_pr_state_preserved_idempotently(self) -> None:
        """Existing pr_state survives a second migration pass (idempotent)."""
        raw: dict[str, object] = {
            "schema_version": 8,
            "tasks": [
                {
                    "ticket_id": "GEN-41",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "pr_state": {
                        "state": "OPEN",
                        "ci_ok": True,
                        "attention_state": "ready_to_approve",
                        "hydrated_at": "2026-07-04T10:00:00+00:00",
                    },
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["pr_state"]["state"] == "OPEN"

    def test_migrate_dev_queue_fills_signoff_default(self) -> None:
        """migrate_dev_queue fills signoff=None on tasks missing the key (v9)."""
        raw: dict[str, object] = {
            "schema_version": 8,
            "tasks": [
                {
                    "ticket_id": "GEN-50",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["signoff"] is None

    def test_migrate_dev_queue_bumps_to_v9(self) -> None:
        """migrate_dev_queue bumps schema_version to current regardless of input."""
        raw: dict[str, object] = {"schema_version": 1, "tasks": []}
        migrated = migrate_dev_queue(raw)
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v9_signoff_preserved_idempotently(self) -> None:
        """Existing signoff value survives a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 9,
            "tasks": [
                {
                    "ticket_id": "GEN-51",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "signoff": "operator",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["signoff"] == "operator"

    def test_migrate_dev_queue_fills_escalation_defaults(self) -> None:
        """migrate_dev_queue fills escalation_parked_at/fired_at=None (v10)."""
        raw: dict[str, object] = {
            "schema_version": 9,
            "tasks": [
                {
                    "ticket_id": "GEN-60",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["escalation_parked_at"] is None
        assert migrated["tasks"][0]["escalation_fired_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v10_escalation_fields_preserved_idempotently(self) -> None:
        """Existing escalation timestamps survive a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 10,
            "tasks": [
                {
                    "ticket_id": "GEN-61",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "escalation_parked_at": "2026-07-01T00:00:00+00:00",
                    "escalation_fired_at": None,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["escalation_parked_at"] == (
            "2026-07-01T00:00:00+00:00"
        )
        assert migrated["tasks"][0]["escalation_fired_at"] is None

    def test_migrate_dev_queue_fills_false_park_recovery_backoff_default(
        self,
    ) -> None:
        """migrate_dev_queue fills false_park_recovery_count=0 /
        false_park_recovery_next_eligible_at=None on tasks missing the keys
        (v11, GitHub #1030)."""
        raw: dict[str, object] = {
            "schema_version": 10,
            "tasks": [
                {
                    "ticket_id": "GEN-70",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["false_park_recovery_count"] == 0
        assert migrated["tasks"][0]["false_park_recovery_next_eligible_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v11_false_park_recovery_backoff_preserved_idempotently(self) -> None:
        """Existing false-park-recovery backoff state survives a second
        migration pass."""
        raw: dict[str, object] = {
            "schema_version": 11,
            "tasks": [
                {
                    "ticket_id": "GEN-71",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "false_park_recovery_count": 2,
                    "false_park_recovery_next_eligible_at": (
                        "2026-07-08T00:00:00+00:00"
                    ),
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["false_park_recovery_count"] == 2
        assert migrated["tasks"][0]["false_park_recovery_next_eligible_at"] == (
            "2026-07-08T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_gate_recipe_failed_default(self) -> None:
        """migrate_dev_queue fills gate_recipe_failed_at=None on tasks missing
        the key (v12, GitHub #1065, RFC 0009)."""
        raw: dict[str, object] = {
            "schema_version": 11,
            "tasks": [
                {
                    "ticket_id": "GEN-80",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["gate_recipe_failed_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v12_gate_recipe_failed_at_preserved_idempotently(self) -> None:
        """Existing gate_recipe_failed_at timestamp survives a second
        migration pass."""
        raw: dict[str, object] = {
            "schema_version": 12,
            "tasks": [
                {
                    "ticket_id": "GEN-81",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "gate_recipe_failed_at": "2026-07-08T00:00:00+00:00",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["gate_recipe_failed_at"] == (
            "2026-07-08T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_escalate_merge_block_default(self) -> None:
        """migrate_dev_queue fills escalate_merge_block_fired_at=None on tasks
        missing the key (v14, GitHub #1099, RFC 0010 P4)."""
        raw: dict[str, object] = {
            "schema_version": 13,
            "tasks": [
                {
                    "ticket_id": "GEN-99",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["escalate_merge_block_fired_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v14_escalate_merge_block_fired_at_preserved_idempotently(self) -> None:
        """Existing escalate_merge_block_fired_at survives a second migration."""
        raw: dict[str, object] = {
            "schema_version": 15,
            "tasks": [
                {
                    "ticket_id": "GEN-100",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "escalate_merge_block_fired_at": "2026-07-11T00:00:00+00:00",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["escalate_merge_block_fired_at"] == (
            "2026-07-11T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_request_reviewer_fired_default(self) -> None:
        """migrate_dev_queue fills request_reviewer_fired_at=None on tasks
        missing the key (v16, GitHub #1197)."""
        raw: dict[str, object] = {
            "schema_version": 15,
            "tasks": [
                {
                    "ticket_id": "GEN-101",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["request_reviewer_fired_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v16_request_reviewer_fired_at_preserved_idempotently(self) -> None:
        """Existing request_reviewer_fired_at survives a second migration."""
        raw: dict[str, object] = {
            "schema_version": 16,
            "tasks": [
                {
                    "ticket_id": "GEN-102",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "request_reviewer_fired_at": "2026-07-14T00:00:00+00:00",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["request_reviewer_fired_at"] == (
            "2026-07-14T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_auto_fix_ci_fired_default(self) -> None:
        """migrate_dev_queue fills auto_fix_ci_fired_at=None on tasks missing
        the key (v17, GitHub #1205)."""
        raw: dict[str, object] = {
            "schema_version": 16,
            "tasks": [
                {
                    "ticket_id": "GEN-103",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["auto_fix_ci_fired_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v17_auto_fix_ci_fired_at_preserved_idempotently(self) -> None:
        """Existing auto_fix_ci_fired_at survives a second migration."""
        raw: dict[str, object] = {
            "schema_version": 17,
            "tasks": [
                {
                    "ticket_id": "GEN-104",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "auto_fix_ci_fired_at": "2026-07-16T00:00:00+00:00",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["auto_fix_ci_fired_at"] == (
            "2026-07-16T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_address_review_fired_default(self) -> None:
        """migrate_dev_queue fills address_review_fired_at=None on tasks missing
        the key (v18, GitHub #1206)."""
        raw: dict[str, object] = {
            "schema_version": 17,
            "tasks": [
                {
                    "ticket_id": "GEN-105",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["address_review_fired_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v18_address_review_fired_at_preserved_idempotently(self) -> None:
        """Existing address_review_fired_at survives a second migration."""
        raw: dict[str, object] = {
            "schema_version": 18,
            "tasks": [
                {
                    "ticket_id": "GEN-106",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "address_review_fired_at": "2026-07-16T00:00:00+00:00",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["address_review_fired_at"] == (
            "2026-07-16T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_last_blocked_result_default(self) -> None:
        """migrate_dev_queue fills last_blocked_result=None on tasks missing
        the key (v19, GitHub #1266)."""
        raw: dict[str, object] = {
            "schema_version": 18,
            "tasks": [
                {
                    "ticket_id": "GEN-107",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["last_blocked_result"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v19_last_blocked_result_preserved_idempotently(self) -> None:
        """Existing last_blocked_result survives a second migration."""
        raw: dict[str, object] = {
            "schema_version": 19,
            "tasks": [
                {
                    "ticket_id": "GEN-108",
                    "client": "test-client",
                    "priority": 0,
                    "status": "failed",
                    "last_blocked_result": {
                        "status": "blocked",
                        "blocker": {"reason": "status_unknown"},
                    },
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["last_blocked_result"] == {
            "status": "blocked",
            "blocker": {"reason": "status_unknown"},
        }

    def test_migrate_dev_queue_fills_cross_repo_override_default(self) -> None:
        """migrate_dev_queue fills cross_repo_override=False on tasks missing the
        key (v20, GitHub #1198)."""
        raw: dict[str, object] = {
            "schema_version": 19,
            "tasks": [
                {
                    "ticket_id": "GEN-201",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["cross_repo_override"] is False
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v20_cross_repo_override_preserved_idempotently(self) -> None:
        """Existing cross_repo_override survives a second migration."""
        raw: dict[str, object] = {
            "schema_version": 20,
            "tasks": [
                {
                    "ticket_id": "GEN-202",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "cross_repo_override": True,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["cross_repo_override"] is True

    def test_migrate_dev_queue_fills_stage_high_water_default_seeded_from_stage(
        self,
    ) -> None:
        """migrate_dev_queue seeds stage_high_water from the task's current
        stage when the key is missing (v21, GitHub #1361)."""
        raw: dict[str, object] = {
            "schema_version": 20,
            "tasks": [
                {
                    "ticket_id": "GEN-203",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "stage": "impl",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stage_high_water"] == "impl"
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_dev_queue_fills_stage_high_water_default_when_stage_also_missing(
        self,
    ) -> None:
        """migrate_dev_queue seeds both stage and stage_high_water to
        DEFAULT_STAGE when a legacy task is missing both keys (v21,
        GitHub #1361)."""
        raw: dict[str, object] = {
            "schema_version": 3,
            "tasks": [
                {
                    "ticket_id": "GEN-204",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stage"] == DEFAULT_STAGE.value == "plan"
        assert migrated["tasks"][0]["stage_high_water"] == DEFAULT_STAGE.value == "plan"
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v21_stage_high_water_preserved_idempotently(self) -> None:
        """Existing stage_high_water survives a second migration pass unchanged,
        even when it differs from the task's current stage (a legitimate
        state: the task regressed backward after reaching REVIEW)."""
        raw: dict[str, object] = {
            "schema_version": 21,
            "tasks": [
                {
                    "ticket_id": "GEN-205",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "stage": "harden",
                    "stage_high_water": "review",
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert twice["tasks"][0]["stage_high_water"] == "review"
        assert twice["tasks"][0]["stage"] == "harden"

    def test_migrate_dev_queue_fills_blocked_reason_default(self) -> None:
        """migrate_dev_queue fills blocked_reason=None on tasks missing
        the key (v22, GitHub #1511)."""
        raw: dict[str, object] = {
            "schema_version": 21,
            "tasks": [
                {
                    "ticket_id": "GEN-206",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["blocked_reason"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_dev_queue_fills_hold_finalize_default(self) -> None:
        """migrate_dev_queue fills hold_finalize=None on tasks missing the key
        (v23, GitHub #1160, RFC 0011 A3)."""
        raw: dict[str, object] = {
            "schema_version": 22,
            "tasks": [
                {
                    "ticket_id": "GEN-1160",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["hold_finalize"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v23_hold_finalize_preserved_idempotently(self) -> None:
        """An existing hold_finalize value survives a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 22,
            "tasks": [
                {
                    "ticket_id": "GEN-1160",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "hold_finalize": "manual",
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert twice["tasks"][0]["hold_finalize"] == "manual"

    def test_migrate_dev_queue_fills_attention_digest_buffered_default(
        self,
    ) -> None:
        """migrate_dev_queue fills attention_digest_buffered_at=None on tasks
        missing the key (v24, GitHub #1162, RFC 0011 A6)."""
        raw: dict[str, object] = {
            "schema_version": 23,
            "tasks": [
                {
                    "ticket_id": "GEN-1162",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["attention_digest_buffered_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v24_attention_digest_buffered_at_preserved_idempotently(
        self,
    ) -> None:
        """An existing attention_digest_buffered_at value survives a second
        migration pass."""
        raw: dict[str, object] = {
            "schema_version": 23,
            "tasks": [
                {
                    "ticket_id": "GEN-1162",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "attention_digest_buffered_at": "2026-07-01T00:00:00+00:00",
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert (
            twice["tasks"][0]["attention_digest_buffered_at"]
            == "2026-07-01T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_salvage_no_sentinel_at_default(self) -> None:
        """migrate_dev_queue fills salvage_no_sentinel_at=None on tasks missing
        the key (v25, GitHub #1638)."""
        raw: dict[str, object] = {
            "schema_version": 24,
            "tasks": [
                {
                    "ticket_id": "GEN-1638",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["salvage_no_sentinel_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v25_salvage_no_sentinel_at_preserved_idempotently(self) -> None:
        """An existing salvage_no_sentinel_at value survives a second
        migration pass."""
        raw: dict[str, object] = {
            "schema_version": 24,
            "tasks": [
                {
                    "ticket_id": "GEN-1638",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "salvage_no_sentinel_at": "2026-07-01T00:00:00+00:00",
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert (
            twice["tasks"][0]["salvage_no_sentinel_at"] == "2026-07-01T00:00:00+00:00"
        )

    def test_migrate_dev_queue_fills_regressed_into_stage_default(self) -> None:
        """migrate_dev_queue fills regressed_into_stage=None on tasks missing
        the key (v27, GitHub #1794)."""
        raw: dict[str, object] = {
            "schema_version": 26,
            "tasks": [
                {
                    "ticket_id": "GEN-60",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["regressed_into_stage"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v27_regressed_into_stage_preserved_idempotently(self) -> None:
        """An already-stamped regressed_into_stage survives a second migration
        pass -- the filler must be additive, never a reset (GitHub #1794)."""
        raw: dict[str, object] = {
            "schema_version": 27,
            "tasks": [
                {
                    "ticket_id": "GEN-1794",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "regressed_into_stage": "impl",
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert twice["tasks"][0]["regressed_into_stage"] == "impl"

    def test_migrate_dev_queue_fills_finalize_regress_branch_head_default(
        self,
    ) -> None:
        """migrate_dev_queue fills finalize_regress_branch_head=None on tasks
        missing the key (v28, GitHub #1717)."""
        raw: dict[str, object] = {
            "schema_version": 27,
            "tasks": [
                {
                    "ticket_id": "GEN-1717",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["finalize_regress_branch_head"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v28_finalize_regress_branch_head_preserved_idempotently(self) -> None:
        """An already-stamped finalize_regress_branch_head survives a second
        migration pass -- the filler must be additive, never a reset (#1717)."""
        raw: dict[str, object] = {
            "schema_version": 28,
            "tasks": [
                {
                    "ticket_id": "GEN-1717B",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "finalize_regress_branch_head": "deadbeef",
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert twice["tasks"][0]["finalize_regress_branch_head"] == "deadbeef"

    def test_migrate_dev_queue_fills_finalize_regress_merge_conflict_detected_default(
        self,
    ) -> None:
        """migrate_dev_queue fills finalize_regress_merge_conflict_detected=False
        on tasks missing the key (v43, GitHub #2421)."""
        raw: dict[str, object] = {
            "schema_version": 42,
            "tasks": [
                {
                    "ticket_id": "GEN-2421",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["finalize_regress_merge_conflict_detected"] is False
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v43_finalize_regress_merge_conflict_detected_preserved_idempotently(
        self,
    ) -> None:
        """An already-raised finalize_regress_merge_conflict_detected survives a
        second migration pass -- the filler is additive, never a reset (#2421)."""
        raw: dict[str, object] = {
            "schema_version": 43,
            "tasks": [
                {
                    "ticket_id": "GEN-2421B",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "finalize_regress_branch_head": "deadbeef",
                    "finalize_regress_merge_conflict_detected": True,
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert twice["tasks"][0]["finalize_regress_merge_conflict_detected"] is True

    def test_v43_row_loads_with_claimed_at_none(self) -> None:
        """A v43 RUNNING row has no claimed_at key; it migrates to v44 with no
        filler and loads with claimed_at None -- a legacy claim of unknown age
        (v44, GitHub #2591; the v13/v38/v40/v42 precedent)."""
        from cw.config import dev_queue_file

        v43_data: dict[str, Any] = {
            "schema_version": 43,
            "tasks": [
                {
                    "ticket_id": "GEN-2591",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "attempts": 1,
                }
            ],
        }

        migrated = migrate_dev_queue(json.loads(json.dumps(v43_data)))
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        assert "claimed_at" not in migrated["tasks"][0]

        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v43_data))
        store = load_dev_queue()
        assert store.schema_version == 71
        assert store.tasks[0].claimed_at is None
        assert store.tasks[0].attempts == 1

    def test_v44_row_loads_with_fix_dispatch_launched_worker_none(self) -> None:
        """A v44 fix-loop row has no fix_dispatch_launched_worker key; it
        migrates to v45 with no filler and loads with the tombstone None --
        no unconfirmed worker was recorded under the older schema (v45,
        GitHub #2590; the v13/v38/v40/v42/v44 precedent)."""
        from cw.config import dev_queue_file

        v44_data: dict[str, Any] = {
            "schema_version": 44,
            "tasks": [
                {
                    "ticket_id": "GEN-2590",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "stage": "review",
                    "fix_dispatch_session_id": "fix-sess",
                }
            ],
        }

        migrated = migrate_dev_queue(json.loads(json.dumps(v44_data)))
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        assert "fix_dispatch_launched_worker" not in migrated["tasks"][0]

        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v44_data))
        store = load_dev_queue()
        assert store.schema_version == 71
        assert store.tasks[0].fix_dispatch_launched_worker is None
        assert store.tasks[0].fix_dispatch_session_id == "fix-sess"

    def test_launched_worker_tombstone_survives_save_load(self) -> None:
        """The #2590 tombstone persists through dev_queue.json unchanged."""
        worker = LaunchedFixWorker(
            surface_ref="abc12345",
            launched_at=datetime(2026, 10, 7, 9, 0, tzinfo=UTC),
            attention_paged_at=datetime(2026, 10, 7, 9, 6, tzinfo=UTC),
        )
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-2590",
                        status=QueueItemStatus.RUNNING,
                        fix_dispatch_session_id="fix-sess",
                        fix_dispatch_launched_worker=worker,
                    )
                ]
            )
        )

        task = load_dev_queue().tasks[0]

        assert task.fix_dispatch_launched_worker == worker
        assert task.fix_dispatch_session_id == "fix-sess"

    def test_migrate_dev_queue_fills_pending_operator_comment_default(self) -> None:
        """migrate_dev_queue fills pending_operator_comment=False on tasks
        missing the key (v29, GitHub #1730)."""
        raw: dict[str, object] = {
            "schema_version": 27,
            "tasks": [
                {
                    "ticket_id": "GEN-61",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["pending_operator_comment"] is False
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v29_pending_operator_comment_preserved_idempotently(self) -> None:
        """An already-raised pending_operator_comment survives a second
        migration pass -- the filler is additive, never a reset (#1730)."""
        raw: dict[str, object] = {
            "schema_version": 29,
            "tasks": [
                {
                    "ticket_id": "GEN-1730",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "pending_operator_comment": True,
                }
            ],
        }
        once = migrate_dev_queue(raw)
        twice = migrate_dev_queue(once)
        assert twice["tasks"][0]["pending_operator_comment"] is True

    def test_v29_migration_fills_both_shared_seam_markers_in_one_pass(self) -> None:
        """A single pre-v28 row gains BOTH shared-seam markers (#1717 + #1730).

        The two fillers were authored on branches that never saw each other, so
        this asserts the composed migrate_dev_queue runs both — a filler dropped
        during a merge/rebase would leave one key absent and fail here.
        """
        raw: dict[str, object] = {
            "schema_version": 27,
            "tasks": [
                {
                    "ticket_id": "GEN-1717-1730",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["finalize_regress_branch_head"] is None
        assert migrated["tasks"][0]["pending_operator_comment"] is False

    def test_migrate_dev_queue_fills_finding_dispositions_default(self) -> None:
        """migrate_dev_queue fills finding_dispositions={} on tasks missing the
        key (v31, GitHub #1838)."""
        raw: dict[str, object] = {
            "schema_version": 29,
            "tasks": [
                {
                    "ticket_id": "GEN-1838",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["finding_dispositions"] == {}
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v31_finding_dispositions_preserved_idempotently(self) -> None:
        """An already-populated ledger survives a second migration pass — the
        filler is additive, never a reset (#1838 R3, forward-only)."""
        ledger = {
            "src/cw/foo.py::bug here": {
                "outcome": "REJECTED",
                "rationale": "settled",
                "recorded_at": "2026-08-16T00:00:00Z",
            }
        }
        raw: dict[str, object] = {
            "schema_version": 31,
            "tasks": [
                {
                    "ticket_id": "GEN-1838",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "finding_dispositions": ledger,
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["finding_dispositions"] == ledger

    def test_migrate_dev_queue_fills_ever_spawned_default(self) -> None:
        """migrate_dev_queue fills ever_spawned=True on tasks missing the key
        (v33, GitHub #1631) -- fail-open, since a legacy row carries no record
        of whether it ever spawned and refusing its completion retroactively
        would be worse than the bug."""
        raw: dict[str, object] = {
            "schema_version": 32,
            "tasks": [
                {
                    "ticket_id": "GEN-1631",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["ever_spawned"] is True
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v33_ever_spawned_preserved_idempotently(self) -> None:
        """An explicit ever_spawned=False survives a second migration pass --
        the filler is additive, never an overwrite back to the fail-open
        default (#1838's v31 precedent)."""
        raw: dict[str, object] = {
            "schema_version": 33,
            "tasks": [
                {
                    "ticket_id": "GEN-1631",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "ever_spawned": False,
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["ever_spawned"] is False

    def test_migrate_dev_queue_fills_pending_fix_dispatch_default(self) -> None:
        """migrate_dev_queue fills pending_fix_dispatch=None (v34, #2017)."""
        raw: dict[str, object] = {
            "schema_version": 33,
            "tasks": [
                {
                    "ticket_id": "GEN-2017",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["pending_fix_dispatch"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_dev_queue_fills_fix_dispatch_session_id_default(self) -> None:
        """migrate_dev_queue fills fix_dispatch_session_id=None (v34, #2017)."""
        raw: dict[str, object] = {
            "schema_version": 33,
            "tasks": [
                {
                    "ticket_id": "GEN-2017",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["fix_dispatch_session_id"] is None

    def test_v34_pending_fix_dispatch_preserved_idempotently(self) -> None:
        """A recorded handoff survives a second migration pass -- the filler is
        additive, never an overwrite back to None. A dropped payload here would
        silently lose the fix loop's entire action list (#2017 R21.4)."""
        pending = {
            "prompt": "fix the MUST_FIX items",
            "label": "fix-2017",
            "cycle": 1,
            "requested_by_session_id": "review-sess",
            "requested_at": "2026-08-26T00:00:00+00:00",
        }
        raw: dict[str, object] = {
            "schema_version": 34,
            "tasks": [
                {
                    "ticket_id": "GEN-2017",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "pending_fix_dispatch": pending,
                    "fix_dispatch_session_id": "fix-sess",
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["pending_fix_dispatch"] == pending
        assert twice["tasks"][0]["fix_dispatch_session_id"] == "fix-sess"

    def test_ticket_task_hold_finalize_rejects_invalid_literal(self) -> None:
        """hold_finalize is a closed Literal: an unrecognised value fails loud."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            TicketTask.model_validate(
                {
                    "ticket_id": "GEN-1160",
                    "client": "test-client",
                    "hold_finalize": "yes",
                }
            )

    def test_migrate_dev_queue_fills_stale_gate_defaults(self) -> None:
        """migrate_dev_queue fills stale_gate_detected_at/blocked_on_pr=None
        on tasks missing the keys (v30, GitHub #1713)."""
        raw: dict[str, object] = {
            "schema_version": 29,
            "tasks": [
                {
                    "ticket_id": "GEN-1713",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stale_gate_detected_at"] is None
        assert migrated["tasks"][0]["blocked_on_pr"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v31_migration_fills_both_v30_and_v31_fields_in_one_pass(self) -> None:
        """A single pre-v30 row gains BOTH #1713's and #1838's fields.

        The two fillers were authored on branches that never saw each other
        (both originally claimed v30), so this asserts the merged
        migrate_dev_queue runs both — a filler dropped while resolving that
        conflict would leave one key absent and fail here.
        """
        raw: dict[str, object] = {
            "schema_version": 29,
            "tasks": [
                {
                    "ticket_id": "GEN-1713-1838",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["stale_gate_detected_at"] is None
        assert migrated["tasks"][0]["blocked_on_pr"] is None
        assert migrated["tasks"][0]["finding_dispositions"] == {}
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_v32_migration_fills_both_v31_and_v32_fields_in_one_pass(self) -> None:
        """A single pre-v31 row gains BOTH #1838's and #1750's fields.

        Same shape as the v30/v31 collision above, one version later: #1838's
        ``finding_dispositions`` (v31) and #1750's ``unproductive_attempts``
        (v32) were authored on branches that never saw each other and both
        originally claimed v31. Resolving that collision meant merging two
        independently-authored fillers into one dispatch loop; a filler dropped
        in the process would leave one key absent and fail here.
        """
        raw: dict[str, object] = {
            "schema_version": 30,
            "tasks": [
                {
                    "ticket_id": "GEN-1838-1750",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["finding_dispositions"] == {}
        assert migrated["tasks"][0]["unproductive_attempts"] == 0
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_dev_queue_fills_watched_prs_default(self) -> None:
        """migrate_dev_queue fills watched_prs=[] on a store missing the key (v15)."""
        raw: dict[str, object] = {"schema_version": 14, "tasks": []}
        migrated = migrate_dev_queue(raw)
        assert migrated["watched_prs"] == []
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_dev_queue_preserves_existing_watched_prs(self) -> None:
        """An existing watched_prs list survives migration untouched (idempotent)."""
        raw: dict[str, object] = {
            "schema_version": 15,
            "tasks": [],
            "watched_prs": [
                {
                    "pr_url": "https://github.com/foo/bar/pull/3",
                    "repo": "foo/bar",
                    "pr_number": 3,
                    "source": "cli",
                    "status": "active",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert isinstance(migrated["watched_prs"], list)
        assert len(migrated["watched_prs"]) == 1
        assert migrated["watched_prs"][0]["pr_number"] == 3

    def test_load_dev_queue_migrates_old_file_watched_prs(
        self, tmp_config_dir: Path
    ) -> None:
        """load_dev_queue fills watched_prs=[] when loading a pre-v15 file."""
        import json

        from cw.config import dev_queue_file

        pre_v15 = {
            "schema_version": 14,
            "tasks": [
                {
                    "ticket_id": "GEN-200",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(pre_v15))
        store = load_dev_queue()
        assert store.watched_prs == []
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION

    def test_load_dev_queue_migrates_v2_file_lane(self, tmp_config_dir: Path) -> None:
        """load_dev_queue applies lane migration when loading a v2 file from disk."""
        import json

        from cw.config import dev_queue_file

        v2_data = {
            "schema_version": 2,
            "tasks": [
                {
                    "ticket_id": "GEN-12",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v2_data))
        store = load_dev_queue()
        assert store.tasks[0].lane == DEFAULT_LANE
        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION

    def test_revert_to_pending_preserves_lane(self, tmp_config_dir: Path) -> None:
        """Lane value is preserved when a RUNNING task is reverted to PENDING."""
        task = TicketTask(
            ticket_id="LANE-RT-1",
            client="test-client",
            lane="batch",
            status=QueueItemStatus.RUNNING,
        )
        with _lock():
            store = load_dev_queue()
            store.tasks.append(task)
            save_dev_queue(store)

        # Simulate revert: mutate status in place (as _apply_queue_mutations does)
        with _lock():
            store = load_dev_queue()
            for t in store.tasks:
                if t.ticket_id == "LANE-RT-1":
                    t.status = QueueItemStatus.PENDING
            save_dev_queue(store)

        # Reload and verify lane preserved
        store = load_dev_queue()
        reverted = next(t for t in store.tasks if t.ticket_id == "LANE-RT-1")
        assert reverted.lane == "batch"
        assert reverted.status == QueueItemStatus.PENDING


# ---------------------------------------------------------------------------
# TestConsumeCompletedSessionsWrapper
# ---------------------------------------------------------------------------


class TestConsumeCompletedSessionsWrapper:
    """Tests for the consume_completed_sessions wrapper in dev_queue."""

    def test_wrapper_delegates_to_dispatch(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """consume_completed_sessions() delegates to dispatch implementation."""
        from cw.dev_queue import consume_completed_sessions

        called: list[int] = []

        def _consume_side_effect() -> int:
            called.append(1)
            return 3

        monkeypatch.setattr(
            "cw.dispatch.consume_completed_sessions",
            _consume_side_effect,
        )
        result = consume_completed_sessions()
        assert result == 3
        assert called == [1]


# ---------------------------------------------------------------------------
# TestWaitForTerminal
# ---------------------------------------------------------------------------


class TestWaitForTerminal:
    """Tests for wait_for_terminal()."""

    @pytest.fixture(autouse=True)
    def _patch_consume(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub consume_completed_sessions so tests don't touch event cursor."""
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.consume_completed_sessions", lambda: 0
        )

    def test_wait_completed_returns_immediately(self, tmp_config_dir: Path) -> None:
        """COMPLETED ticket returns on the first load, no polling."""
        task = TicketTask(
            ticket_id="GEN-1",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            session_id="sess-1",
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        result = wait_for_terminal("GEN-1", "genhealth", timeout=5, poll_interval=0)
        assert result.status == QueueItemStatus.COMPLETED
        assert result.session_id == "sess-1"

    def test_wait_failed_returns_immediately(self, tmp_config_dir: Path) -> None:
        """FAILED ticket returns immediately."""
        task = TicketTask(
            ticket_id="GEN-2",
            client="genhealth",
            status=QueueItemStatus.FAILED,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        result = wait_for_terminal("GEN-2", "genhealth", timeout=5, poll_interval=0)
        assert result.status == QueueItemStatus.FAILED

    def test_wait_cancelled_returns_immediately(self, tmp_config_dir: Path) -> None:
        """CANCELLED ticket returns immediately."""
        task = TicketTask(
            ticket_id="GEN-3",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        result = wait_for_terminal("GEN-3", "genhealth", timeout=5, poll_interval=0)
        assert result.status == QueueItemStatus.CANCELLED

    def test_wait_blocked_on_user_returns_immediately(
        self, tmp_config_dir: Path
    ) -> None:
        """BLOCKED_ON_USER ticket returns immediately."""
        task = TicketTask(
            ticket_id="GEN-4",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        result = wait_for_terminal("GEN-4", "genhealth", timeout=5, poll_interval=0)
        assert result.status == QueueItemStatus.BLOCKED_ON_USER

    def test_wait_already_terminal_at_start(self, tmp_config_dir: Path) -> None:
        """Already-COMPLETED ticket never enters the polling loop."""
        task = TicketTask(
            ticket_id="GEN-5",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        # timeout=0 — would immediately time out if polling were entered
        result = wait_for_terminal("GEN-5", "genhealth", timeout=0, poll_interval=0)
        assert result.status == QueueItemStatus.COMPLETED

    def test_wait_running_then_completed(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RUNNING on first tick, COMPLETED on second tick."""
        task = TicketTask(
            ticket_id="GEN-6",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-6",
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        call_count = 0

        def _side_effect() -> int:
            nonlocal call_count
            call_count += 1
            # On the second consume call, transition the task to COMPLETED
            if call_count >= 2:
                updated = load_dev_queue()
                for t in updated.tasks:
                    if t.ticket_id == "GEN-6":
                        t.status = QueueItemStatus.COMPLETED
                save_dev_queue(updated)
            return 0

        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.consume_completed_sessions", _side_effect
        )

        result = wait_for_terminal("GEN-6", "genhealth", timeout=60, poll_interval=0)
        assert result.status == QueueItemStatus.COMPLETED
        assert call_count >= 2

    def test_wait_timeout_raises(self, tmp_config_dir: Path) -> None:
        """Stays RUNNING past timeout → raises TimeoutError."""
        task = TicketTask(
            ticket_id="GEN-7",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        with pytest.raises(TimeoutError):
            wait_for_terminal("GEN-7", "genhealth", timeout=0, poll_interval=0)

    def test_wait_not_found_raises_cw_error(self, tmp_config_dir: Path) -> None:
        """Ticket not in queue raises CwError."""
        store = DevQueueStore(tasks=[])
        save_dev_queue(store)

        with pytest.raises(CwError, match="No dev-queue task found"):
            wait_for_terminal("GEN-999", "genhealth", timeout=5, poll_interval=0)

    def test_wait_session_id_none(self, tmp_config_dir: Path) -> None:
        """session_id=None on a terminal task does not cause errors."""
        task = TicketTask(
            ticket_id="GEN-8",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            session_id=None,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        result = wait_for_terminal("GEN-8", "genhealth", timeout=5, poll_interval=0)
        assert result.status == QueueItemStatus.COMPLETED
        assert result.session_id is None


# ---------------------------------------------------------------------------
# TestFindTicket
# ---------------------------------------------------------------------------


class TestFindTicket:
    """Tests for _find_ticket() multi-record disambiguation.

    Regression for GitHub issue #506: when a ticket is re-enqueued after
    a terminal run, _find_ticket must prefer the active (non-terminal)
    record over the stale terminal one.
    """

    def test_find_prefers_active_over_terminal_completed(
        self, tmp_config_dir: Path
    ) -> None:
        """PENDING record returned when COMPLETED + PENDING exist for same ticket."""
        terminal = TicketTask(
            ticket_id="GEN-9",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )
        active = TicketTask(
            ticket_id="GEN-9",
            client="genhealth",
            status=QueueItemStatus.PENDING,
        )
        store = DevQueueStore(tasks=[terminal, active])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-9", "genhealth")
        assert result.status == QueueItemStatus.PENDING

    def test_find_prefers_running_over_terminal_completed(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING record returned when COMPLETED + RUNNING exist for same ticket."""
        terminal = TicketTask(
            ticket_id="GEN-10",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )
        active = TicketTask(
            ticket_id="GEN-10",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-10",
        )
        store = DevQueueStore(tasks=[terminal, active])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-10", "genhealth")
        assert result.status == QueueItemStatus.RUNNING
        assert result.session_id == "sess-10"

    def test_find_returns_terminal_when_no_active(self, tmp_config_dir: Path) -> None:
        """Terminal record returned when no active record exists (backward compat)."""
        terminal = TicketTask(
            ticket_id="GEN-11",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )
        store = DevQueueStore(tasks=[terminal])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-11", "genhealth")
        assert result.status == QueueItemStatus.COMPLETED

    def test_wait_for_terminal_skips_stale_completed_record(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """wait_for_terminal does not resolve immediately on stale COMPLETED record.

        When a ticket was completed then re-enqueued (PENDING), the stale
        COMPLETED record must not cause wait_for_terminal to return early.
        The active PENDING record should be returned and polling should proceed.
        """
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.consume_completed_sessions", lambda: 0
        )

        stale_terminal = TicketTask(
            ticket_id="GEN-12",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )
        active_pending = TicketTask(
            ticket_id="GEN-12",
            client="genhealth",
            status=QueueItemStatus.PENDING,
        )
        store = DevQueueStore(tasks=[stale_terminal, active_pending])
        save_dev_queue(store)

        # timeout=0 means it should time out (not resolve early on stale record)
        with pytest.raises(TimeoutError):
            wait_for_terminal("GEN-12", "genhealth", timeout=0, poll_interval=0)

    def test_find_cancelled_plus_running_returns_running(
        self, tmp_config_dir: Path
    ) -> None:
        """RUNNING task wins over old CANCELLED task — regression for #579."""
        from datetime import UTC, datetime, timedelta

        old_ts = datetime(2025, 1, 1, tzinfo=UTC)
        new_ts = old_ts + timedelta(hours=1)
        cancelled = TicketTask(
            ticket_id="GEN-579",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
            created_at=old_ts,
        )
        running = TicketTask(
            ticket_id="GEN-579",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-579",
            created_at=new_ts,
        )
        store = DevQueueStore(tasks=[cancelled, running])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-579", "genhealth")
        assert result.status == QueueItemStatus.RUNNING
        assert result.session_id == "sess-579"

    def test_find_completed_only_returns_completed(self, tmp_config_dir: Path) -> None:
        """Only a COMPLETED task in queue → returns it (no live tasks)."""
        task = TicketTask(
            ticket_id="GEN-580",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-580", "genhealth")
        assert result.status == QueueItemStatus.COMPLETED

    def test_find_multi_live_returns_newest_and_warns(
        self, tmp_config_dir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two live PENDING tasks → newest created_at wins; warning on stderr."""
        from datetime import UTC, datetime, timedelta

        old_ts = datetime(2025, 2, 1, tzinfo=UTC)
        new_ts = old_ts + timedelta(hours=2)
        older = TicketTask(
            ticket_id="GEN-581",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            created_at=old_ts,
        )
        newer = TicketTask(
            ticket_id="GEN-581",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            created_at=new_ts,
        )
        store = DevQueueStore(tasks=[older, newer])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-581", "genhealth")
        assert result.created_at == new_ts
        captured = capsys.readouterr()
        assert "Warning" in captured.err
        assert "GEN-581" in captured.err

    def test_find_blocked_on_user_beats_cancelled(self, tmp_config_dir: Path) -> None:
        """BLOCKED_ON_USER wins over CANCELLED when no live (PENDING/RUNNING) task."""
        from datetime import UTC, datetime, timedelta

        old_ts = datetime(2025, 3, 1, tzinfo=UTC)
        new_ts = old_ts + timedelta(minutes=30)
        cancelled = TicketTask(
            ticket_id="GEN-582",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
            created_at=old_ts,
        )
        blocked = TicketTask(
            ticket_id="GEN-582",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            created_at=new_ts,
        )
        store = DevQueueStore(tasks=[cancelled, blocked])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-582", "genhealth")
        assert result.status == QueueItemStatus.BLOCKED_ON_USER

    def test_find_explicit_created_at_tiebreak(self, tmp_config_dir: Path) -> None:
        """Two RUNNING tasks → max created_at wins regardless of list position."""
        from datetime import UTC, datetime, timedelta

        base = datetime(2025, 4, 1, tzinfo=UTC)
        earlier = TicketTask(
            ticket_id="GEN-583",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-old",
            created_at=base,
        )
        later = TicketTask(
            ticket_id="GEN-583",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-new",
            created_at=base + timedelta(hours=3),
        )
        # Put the later one FIRST in the list to confirm max() not index
        store = DevQueueStore(tasks=[later, earlier])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-583", "genhealth")
        assert result.session_id == "sess-new"

    def test_find_ticket_prefers_awaiting_signoff_over_terminal_duplicate(
        self, tmp_config_dir: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF wins over CANCELLED (mirrors BLOCKED_ON_USER).

        See GitHub #990.
        """
        from datetime import UTC, datetime, timedelta

        old_ts = datetime(2025, 5, 1, tzinfo=UTC)
        new_ts = old_ts + timedelta(minutes=30)
        cancelled = TicketTask(
            ticket_id="GEN-990",
            client="genhealth",
            status=QueueItemStatus.CANCELLED,
            created_at=old_ts,
        )
        signoff_parked = TicketTask(
            ticket_id="GEN-990",
            client="genhealth",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            created_at=new_ts,
        )
        store = DevQueueStore(tasks=[cancelled, signoff_parked])
        save_dev_queue(store)

        loaded = load_dev_queue()
        result = _find_ticket(loaded, "GEN-990", "genhealth")
        assert result.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF


# ---------------------------------------------------------------------------
# TestMoveTicket
# ---------------------------------------------------------------------------


class TestMoveTicket:
    """Tests for move_ticket()."""

    def test_move_ticket_pending_success(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """PENDING ticket moves to target lane; returns dict describing the move."""
        from cw.dev_queue import move_ticket

        _setup_client_with_lanes(
            tmp_config_dir, tmp_path, "genhealth", ["default", "fast"]
        )
        task = TicketTask(
            ticket_id="GEN-200",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = move_ticket("GEN-200", "genhealth", to_lane="fast")

        assert result == {
            "from_lane": "default",
            "to_lane": "fast",
            "from_priority": None,
            "to_priority": None,
        }
        store = load_dev_queue()
        moved = next(t for t in store.tasks if t.ticket_id == "GEN-200")
        assert moved.lane == "fast"

    def test_move_ticket_running_raises_lane_move_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """RUNNING ticket raises LaneMoveError."""
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneMoveError

        _setup_client_with_lanes(
            tmp_config_dir, tmp_path, "genhealth", ["default", "fast"]
        )
        task = TicketTask(
            ticket_id="GEN-201",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(LaneMoveError):
            move_ticket("GEN-201", "genhealth", "fast")

    def test_move_ticket_blocked_on_user_raises_lane_move_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """BLOCKED_ON_USER ticket raises LaneMoveError."""
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneMoveError

        _setup_client_with_lanes(
            tmp_config_dir, tmp_path, "genhealth", ["default", "fast"]
        )
        task = TicketTask(
            ticket_id="GEN-202",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(LaneMoveError):
            move_ticket("GEN-202", "genhealth", "fast")

    def test_move_ticket_rejects_awaiting_signoff(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF ticket raises LaneMoveError (#990)."""
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneMoveError

        _setup_client_with_lanes(
            tmp_config_dir, tmp_path, "genhealth", ["default", "fast"]
        )
        task = TicketTask(
            ticket_id="GEN-204",
            client="genhealth",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(LaneMoveError):
            move_ticket("GEN-204", "genhealth", "fast")

    def test_move_ticket_undeclared_lane_raises_lane_not_found_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Undeclared target lane raises LaneNotFoundError."""
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneNotFoundError

        _setup_client_with_lanes(tmp_config_dir, tmp_path, "genhealth", ["default"])
        task = TicketTask(
            ticket_id="GEN-203",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            lane="default",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(LaneNotFoundError):
            move_ticket("GEN-203", "genhealth", "undeclared-lane")

    def test_move_ticket_not_found_raises_cw_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Non-existent ticket raises CwError."""
        from cw.dev_queue import move_ticket

        _setup_client_with_lanes(
            tmp_config_dir, tmp_path, "genhealth", ["default", "fast"]
        )
        save_dev_queue(DevQueueStore(tasks=[]))

        with pytest.raises(CwError, match="No dev-queue task found"):
            move_ticket("GEN-MISSING", "genhealth", "fast")

    def test_move_ticket_priority_only_success(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Priority-only move (no to_lane) edits priority; lane is untouched."""
        from cw.dev_queue import move_ticket

        _setup_client_with_lanes(tmp_config_dir, tmp_path, "genhealth", ["default"])
        task = TicketTask(
            ticket_id="T1",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            priority=0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = move_ticket("T1", "genhealth", priority=5)

        assert result == {
            "from_lane": None,
            "to_lane": None,
            "from_priority": 0,
            "to_priority": 5,
        }
        store = load_dev_queue()
        moved = next(t for t in store.tasks if t.ticket_id == "T1")
        assert moved.priority == 5
        assert moved.lane == DEFAULT_LANE

    def test_move_ticket_lane_and_priority_together(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """to_lane and priority given together mutate atomically, one save."""
        from cw.dev_queue import move_ticket

        _setup_client_with_lanes(
            tmp_config_dir, tmp_path, "genhealth", ["default", "fast"]
        )
        task = TicketTask(
            ticket_id="T1",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            lane="default",
            priority=0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = move_ticket("T1", "genhealth", to_lane="fast", priority=5)

        assert result == {
            "from_lane": "default",
            "to_lane": "fast",
            "from_priority": 0,
            "to_priority": 5,
        }
        store = load_dev_queue()
        moved = next(t for t in store.tasks if t.ticket_id == "T1")
        assert moved.lane == "fast"
        assert moved.priority == 5

    def test_move_ticket_priority_only_running_raises_lane_move_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """RUNNING ticket rejects a priority-only move too, not just lane moves."""
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneMoveError

        _setup_client_with_lanes(tmp_config_dir, tmp_path, "genhealth", ["default"])
        task = TicketTask(
            ticket_id="T1",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            priority=0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(LaneMoveError):
            move_ticket("T1", "genhealth", priority=5)

    def test_move_ticket_priority_negative_allowed(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No bounds are enforced on priority -- a negative value succeeds."""
        from cw.dev_queue import move_ticket

        _setup_client_with_lanes(tmp_config_dir, tmp_path, "genhealth", ["default"])
        task = TicketTask(
            ticket_id="T1",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            priority=0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = move_ticket("T1", "genhealth", priority=-3)

        assert result["to_priority"] == -3
        store = load_dev_queue()
        moved = next(t for t in store.tasks if t.ticket_id == "T1")
        assert moved.priority == -3


# ---------------------------------------------------------------------------
# TestCLIDevQueueMove — cw dev-queue move
# ---------------------------------------------------------------------------


class TestCLIDevQueueMove:
    """CLI-level coverage for `cw dev-queue move` (#2312)."""

    def _seed_task(
        self,
        tmp_dev_queue: Path,
        *,
        status: QueueItemStatus = QueueItemStatus.PENDING,
        priority: int = 0,
        lane: str = "default",
    ) -> None:
        """Seed T1 for the CLI move tests."""
        _setup_client_with_lanes(
            tmp_dev_queue, tmp_dev_queue, "client", ["default", "fast"]
        )
        task = TicketTask(
            ticket_id="T1",
            client="client",
            status=status,
            lane=lane,
            priority=priority,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

    def _capture_events(self, monkeypatch: pytest.MonkeyPatch) -> list[CapturedEvent]:
        events: list[CapturedEvent] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue.crud.record_event",
            lambda etype, payload=None, **kw: events.append(
                (etype, payload or {}, kw.get("correlation_id"))
            ),
        )
        return events

    def test_move_cli_to_lane_only(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_task(tmp_dev_queue)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "move", "T1", "-c", "client", "--to", "fast"]
        )
        assert result.exit_code == 0, result.output
        assert "Moved T1 (client): default -> fast" in result.output
        moved = [e for e in events if e[0] == OrchestratorEventType.TICKET_MOVED]
        assert len(moved) == 1
        reprioritized = [
            e for e in events if e[0] == OrchestratorEventType.TICKET_REPRIORITIZED
        ]
        assert reprioritized == []

    def test_move_cli_priority_only(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_task(tmp_dev_queue)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "move", "T1", "-c", "client", "--priority", "5"]
        )
        assert result.exit_code == 0, result.output
        assert "Reprioritized T1 (client): 0 -> 5" in result.output
        reprioritized = [
            e for e in events if e[0] == OrchestratorEventType.TICKET_REPRIORITIZED
        ]
        assert len(reprioritized) == 1
        moved = [e for e in events if e[0] == OrchestratorEventType.TICKET_MOVED]
        assert moved == []

    def test_move_cli_both_flags(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_task(tmp_dev_queue)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "move",
                "T1",
                "-c",
                "client",
                "--to",
                "fast",
                "--priority",
                "5",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Moved T1 (client): default -> fast" in result.output
        assert "Reprioritized T1 (client): 0 -> 5" in result.output
        moved = [e for e in events if e[0] == OrchestratorEventType.TICKET_MOVED]
        reprioritized = [
            e for e in events if e[0] == OrchestratorEventType.TICKET_REPRIORITIZED
        ]
        assert len(moved) == 1
        assert len(reprioritized) == 1

    def test_move_cli_neither_flag_errors(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_task(tmp_dev_queue)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "move", "T1", "-c", "client"])
        assert result.exit_code != 0
        assert "Must pass --to and/or --priority" in result.output
        assert events == []
        store = load_dev_queue()
        unchanged = next(t for t in store.tasks if t.ticket_id == "T1")
        assert unchanged.lane == "default"
        assert unchanged.priority == 0

    def test_move_cli_priority_on_running_task_errors(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_task(tmp_dev_queue, status=QueueItemStatus.RUNNING)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "move", "T1", "-c", "client", "--priority", "5"]
        )
        assert result.exit_code != 0
        assert "running" in result.output.lower()
        assert events == []

    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.COMPLETED,
            QueueItemStatus.FAILED,
            QueueItemStatus.CANCELLED,
        ],
    )
    def test_move_cli_priority_on_terminal_task_errors(
        self,
        tmp_dev_queue: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: QueueItemStatus,
    ) -> None:
        self._seed_task(tmp_dev_queue, status=status)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "move", "T1", "-c", "client", "--priority", "5"]
        )
        assert result.exit_code != 0
        assert status.value in result.output
        assert "Only PENDING" in result.output
        assert events == []
        store = load_dev_queue()
        unchanged = next(t for t in store.tasks if t.ticket_id == "T1")
        assert unchanged.status == status
        assert unchanged.priority == 0

    def test_move_cli_short_flag_p(
        self, tmp_dev_queue: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._seed_task(tmp_dev_queue)
        events = self._capture_events(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "move", "T1", "-c", "client", "-p", "5"]
        )
        assert result.exit_code == 0, result.output
        assert "Reprioritized T1 (client): 0 -> 5" in result.output
        reprioritized = [
            e for e in events if e[0] == OrchestratorEventType.TICKET_REPRIORITIZED
        ]
        assert len(reprioritized) == 1


# ---------------------------------------------------------------------------
# TestDevQueueTasks — cw dev-queue tasks
# ---------------------------------------------------------------------------


class TestDevQueueTasks:
    def _three_tasks(self) -> list[TicketTask]:
        return [
            TicketTask(
                ticket_id="238",
                client="claude-workspace",
                status=QueueItemStatus.RUNNING,
                session_id="sess0001",
                attempts=2,
                lane="default",
            ),
            TicketTask(
                ticket_id="239",
                client="claude-workspace",
                status=QueueItemStatus.PENDING,
                session_id=None,
                attempts=0,
                lane="default",
            ),
            TicketTask(
                ticket_id="240",
                client="other-client",
                status=QueueItemStatus.COMPLETED,
                session_id="sess0003",
                attempts=1,
                lane="fast",
            ),
        ]

    def test_tasks_json_all(self, tmp_config_dir: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=self._three_tasks()))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks", "--json"])
        assert result.exit_code == 0
        tasks = json.loads(result.output)
        assert isinstance(tasks, list)
        assert len(tasks) == 3
        # #3634: plus the additive blocked_on_repo projection key.
        # #4042: minus the recovery-only fields of an unconfigured row.
        dumped_fields = set(TicketTask.model_fields) - RECOVERY_ONLY_FIELDS
        assert set(tasks[0].keys()) == dumped_fields | {"blocked_on_repo"}

    def test_tasks_json_emits_every_field_of_a_recovered_row(
        self, tmp_config_dir: Path
    ) -> None:
        """#4042: populated recovery fields are emitted like any other field."""
        task = make_recovered_task()
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = CliRunner().invoke(main, ["dev-queue", "tasks", "--json"])

        assert result.exit_code == 0, result.output
        row = json.loads(result.output)[0]
        assert set(row) == set(TicketTask.model_fields) | {"blocked_on_repo"}
        dumped = task.model_dump(mode="json")
        assert {name: row[name] for name in RECOVERY_ONLY_FIELDS} == {
            name: dumped[name] for name in RECOVERY_ONLY_FIELDS
        }

    def test_tasks_filter_by_client(self, tmp_config_dir: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=self._three_tasks()))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "tasks", "--client", "claude-workspace", "--json"]
        )
        assert result.exit_code == 0
        tasks = json.loads(result.output)
        assert len(tasks) == 2
        assert all(t["client"] == "claude-workspace" for t in tasks)

    def test_tasks_filter_by_status(self, tmp_config_dir: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=self._three_tasks()))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "tasks", "--status", "running", "--json"]
        )
        assert result.exit_code == 0
        tasks = json.loads(result.output)
        assert len(tasks) == 1
        assert tasks[0]["ticket_id"] == "238"
        assert tasks[0]["status"] == "running"

    def test_tasks_filter_by_ticket(self, tmp_config_dir: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=self._three_tasks()))
        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "tasks", "--ticket", "238", "--json"]
        )
        assert result.exit_code == 0
        tasks = json.loads(result.output)
        assert len(tasks) == 1
        assert tasks[0]["ticket_id"] == "238"

    def test_tasks_human_output_columns(self, tmp_config_dir: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=self._three_tasks()))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0
        assert "TICKET_ID" in result.output
        assert "CLIENT" in result.output
        assert "STATUS" in result.output
        assert "SESSION_ID" in result.output
        assert "ATTEMPTS" in result.output
        assert "UNPRODUCTIVE" in result.output
        assert "LANE" in result.output
        assert "DISPOSITION" in result.output
        assert "PR" in result.output

    def test_tasks_empty_output(self, tmp_config_dir: Path) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "tasks"])
        assert result.exit_code == 0
        assert "No tasks found" in result.output


# ---------------------------------------------------------------------------
# Helpers for approve/requeue/unblock tests
# ---------------------------------------------------------------------------


def _write_client_yaml(
    tmp_config_dir: Path,
    tmp_path: Path,
    *,
    extra: Mapping[str, object] | None = None,
) -> None:
    """Write a minimal clients.yaml for 'genhealth' with default workspace."""
    write_clients_yaml(
        ClientSpec("genhealth", tmp_path / "ws", extra=extra or {}),
        ensure_workspaces=True,
    )


def _make_blocked_task(
    ticket_id: str = "GEN-500",
    client: str = "genhealth",
    stage: Stage = Stage.PLAN,
    session_id: str | None = "sess1234",
    status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    disposition: str | None = None,
    scope_hint: str | None = None,
    lane: str = DEFAULT_LANE,
    blocked_reason: str | None = None,
) -> TicketTask:
    return _make_ticket_task(
        ticket_id=ticket_id,
        client=client,
        status=status,
        stage=stage,
        session_id=session_id,
        disposition=disposition,
        scope_hint=scope_hint,
        lane=lane,
        blocked_reason=blocked_reason,
    )


def _make_session(
    session_id: str = "sess1234",
    last_result: dict[str, object] | None = None,
    reap_reason: ReapReason | None = None,
    workspace_path: Path | None = None,
) -> Session:
    """Build a Session with minimal required fields."""

    return _make_daemon_session(
        id=session_id,
        name=f"genhealth/impl-{session_id}",
        client="genhealth",
        workspace_path=workspace_path or default_path("ws"),
        surface_ref=None,
        worktree_path=None,
        started_at=datetime.now(UTC),
        last_result=last_result,
        reap_reason=reap_reason,
    )


_RECONCILED_DRAFT_BODY = "# Plan — reconciled draft\n\nreconciled body\n"
_RECONCILED_DRAFT_FINGERPRINT = hashlib.sha256(
    _RECONCILED_DRAFT_BODY.encode("utf-8")
).hexdigest()


def _seed_plan_worktree(
    task: TicketTask,
    worktree: Path,
    *,
    plan: str | None = None,
    draft: str | None = None,
) -> Path:
    """Stamp *task*'s worktree and seed its ``.cw/`` plan files (#2342)."""
    task.worktree_path = worktree
    cw_dir = worktree / ".cw"
    cw_dir.mkdir(parents=True)
    if plan is not None:
        (cw_dir / "plan.md").write_text(plan, encoding="utf-8")
    if draft is not None:
        (cw_dir / "plan-draft.md").write_text(draft, encoding="utf-8")
    return cw_dir


# #2311 -- ticket-body drift detection at approve time. The draft's
# `plan-stage-last-evaluated` marker persists the body_sha the plan stage
# evaluated; the live body either still hashes to it or was edited since.
# Both sides hash through the one shared ``compute_body_sha`` (#2761).
_EVALUATED_TICKET_BODY = "Original ticket body.\n"
_EDITED_TICKET_BODY = "Original ticket body.\n\nNew binding requirement.\n"
_EVALUATED_BODY_SHA = compute_body_sha(_EVALUATED_TICKET_BODY)
_EDITED_BODY_SHA = compute_body_sha(_EDITED_TICKET_BODY)
# Bookkeeping lines are stripped by the Plan-draft fingerprint rule, so this
# draft's fingerprint is _RECONCILED_DRAFT_FINGERPRINT.
_BODY_EVALUATED_DRAFT = (
    "<!-- plan-stage-scan-round: 1 -->\n"
    "<!-- plan-stage-last-evaluated: operator_comment=none|body_sha="
    + _EVALUATED_BODY_SHA
    + " -->\n"
    + _RECONCILED_DRAFT_BODY
)


def _stub_fetch_issue_body(
    monkeypatch: pytest.MonkeyPatch, body: str | None
) -> list[tuple[str, object]]:
    """Stub approval's ``fetch_issue_body`` binding; return its call log."""
    calls: list[tuple[str, object]] = []

    def _fake(ticket_id: str, timeout: int, *, cwd: Path | None = None) -> str | None:
        calls.append((ticket_id, cwd))
        return body

    monkeypatch.setattr("cw.dev_queue.approval.fetch_issue_body", _fake)
    return calls


# ---------------------------------------------------------------------------
# TestApproveTicket — approve_ticket() mutation function
# ---------------------------------------------------------------------------


class TestApproveTicket:
    """Tests for approve_ticket()."""

    def test_approve_plan_pending_advances_to_impl(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """plan_pending_approval BLOCKED task advances to impl PENDING when the
        plan-of-record is already quality-reviewed (#968)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess0001")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0001",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "plan"
        assert result["to_stage"] == "impl"
        assert result["plan_requeued"] is False
        assert result["plan_promoted"] is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.stage_base_ref is None

    def test_approve_then_re_park_starts_escalation_latch_fresh(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Q5 regression: approve clears a stale latch; a subsequent re-park
        starts the escalation window fresh rather than inheriting the old
        (stale) parked_at/fired_at timestamps (#1015)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        stale_parked_at = datetime(2020, 1, 1, tzinfo=UTC)
        stale_fired_at = datetime(2020, 1, 1, tzinfo=UTC)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess0001")
        task.escalation_parked_at = stale_parked_at
        task.escalation_fired_at = stale_fired_at
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0001",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        approve_ticket("GEN-500", "genhealth")

        store = load_dev_queue()
        approved = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert approved.escalation_parked_at is None
        assert approved.escalation_fired_at is None

        # Re-park the same row (simulating a fresh BLOCKED_ON_USER episode) —
        # the latch must start clean, not resurrect the stale 2020 timestamps.
        transition_task_status(approved, QueueItemStatus.BLOCKED_ON_USER)
        save_dev_queue(store)
        store = load_dev_queue()
        reparked = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert reparked.escalation_parked_at is None
        assert reparked.escalation_fired_at is None

    def test_approve_review_pending_advances_to_finalize(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """review_pending_approval BLOCKED task advances to finalize PENDING."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess0002")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0002",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE

    def test_approve_wrong_last_result_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Non-approval last_result status raises ApproveGateError."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess0003")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0003",
            last_result={"status": "ambiguities_pending_resolution"},
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError, match="not at an approval gate"):
            approve_ticket("GEN-500", "genhealth")

    def test_approve_fails_closed_on_branch_staleness_park(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#1823: a branch-staleness park cannot be released by ``approve``.

        The row still carries ``review_pending_approval`` on its *sentinel* --
        the staleness gate diverges only ``task.disposition`` -- so without the
        explicit disposition check in ``_not_at_approval_gate`` the row would
        read as "at the approval gate" and silently ship a stale tree.
        """
        from cw.config import save_state
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION, approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess0009",
            disposition=BRANCH_STALENESS_GATE_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0009",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError, match="not at an approval gate"):
            approve_ticket("GEN-500", "genhealth")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.REVIEW
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_approve_fails_closed_on_review_staleness_park(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2123: a review-staleness park cannot be released by ``approve``.

        Identical reasoning to the branch-staleness override above: the gate
        diverges only ``task.disposition``, leaving the sentinel reading
        ``review_pending_approval``. Without the explicit check the row would
        read as "at the approval gate" and ship a tree no reviewer saw --
        which is the incident #2123 exists to close, since ``requeue`` on a
        review-stage park is exactly how that row got here.
        """
        from cw.config import save_state
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION, approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess0010",
            disposition=REVIEW_STALENESS_GATE_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0010",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError, match="not at an approval gate"):
            approve_ticket("GEN-500", "genhealth")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.REVIEW
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_approve_missing_session_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Task with unknown session_id raises ApproveGateError."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="no-such-session")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        with pytest.raises(ApproveGateError, match="session not found"):
            approve_ticket("GEN-500", "genhealth")

    def test_approve_non_blocked_task_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """PENDING task raises ApproveGateError (wrong status)."""
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="GEN-500",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(ApproveGateError, match="expected BLOCKED_ON_USER"):
            approve_ticket("GEN-500", "genhealth")

    def test_approve_null_last_result_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Session exists but last_result=None raises ApproveGateError."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess0004")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(session_id="sess0004", last_result=None)
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError, match="not at an approval gate"):
            approve_ticket("GEN-500", "genhealth")

    def test_approve_terminal_stage_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Task at terminal pipeline stage raises ApproveGateError."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.FINALIZE, session_id="sess0005")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess0005",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError, match="terminal stage"):
            approve_ticket("GEN-500", "genhealth")

    # -- Operator-signoff gates (RFC 0007 Phase 3, #990) ---------------------

    def test_approve_ticket_returns_awaiting_signoff_false_on_plain_advance(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ordinary (no-signoff) approval returns awaiting_signoff=False."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-plain-1")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-plain-1",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is False
        assert result["to_stage"] == "impl"

    def test_approve_small_signoff_parked_ticket_clears_to_finalize_pending(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF at REVIEW -> approve clears to FINALIZE PENDING.

        No session/last_result validation on this arm -- the signoff gate is
        purely an operator-authorization state, not an AutoDevResult approval
        gate (#990).
        """
        from cw.dev_queue import approve_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is False
        assert result["from_stage"] == "review"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.FINALIZE

    def test_approve_signoff_parked_at_terminal_stage_of_review_less_lane_completes(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF at the terminal stage of a pipeline with no
        REVIEW stage -> COMPLETED (#2762). Covers TERMINAL_NO_REVIEW through
        _clear_signoff_gate's stage_position(...).is_terminal check; the
        neighbor test uses the default pipeline, which has REVIEW."""
        from cw.dev_queue import approve_ticket

        _setup_client_with_pipeline_stages(
            tmp_config_dir, tmp_path, ["impl", "finalize"]
        )
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is False
        assert result["from_stage"] == "finalize"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.COMPLETED
        assert t.disposition == "signoff_gate"

    def test_approve_signoff_parked_at_terminal_stage_completes(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF already at the terminal stage -> COMPLETED.

        Exercises _clear_signoff_gate's terminal-stage branch (mirrors
        _stage_advance_unchecked's COMPLETED arm) -- this is the second
        approve in the large-ticket two-approval flow once the stage pointer
        has already been advanced to the pipeline's last stage.
        """
        from cw.dev_queue import approve_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is False
        assert result["from_stage"] == "finalize"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.COMPLETED
        assert t.disposition == "signoff_gate"

    def test_approve_large_review_pending_with_signoff_parks(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """review_pending_approval at REVIEW + ticket signoff -> re-routes to
        AWAITING_OPERATOR_SIGNOFF instead of advancing straight to FINALIZE."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-signoff-1")
        task.signoff = "operator"
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-signoff-1",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is True
        assert result["from_stage"] == "review"
        assert result["to_stage"] == "review"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert t.disposition == "signoff_gate"
        assert t.stage == Stage.REVIEW

    def test_approve_signoff_park_emits_session_needs_attention(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The `approve` CLI path's own signoff-park site (approval.py) emits
        SESSION_NEEDS_ATTENTION too, via the shared _park_signoff_gate helper
        (#1552). The emit executes inside cw.dispatch.review_gates (where
        _park_signoff_gate is defined since the #1823 extraction) regardless of
        the calling module."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.dispatch import _SIGNOFF_GATE_REASON
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-signoff-attn")
        task.signoff = "operator"
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-signoff-attn",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is True
        assert len(attention) == 1
        _, payload, correlation_id = attention[0]
        assert payload["paused_status"] == _SIGNOFF_GATE_REASON
        assert payload["breadcrumbs"] == ""
        assert payload["ticket_id"] == "GEN-500"
        assert payload["client"] == "genhealth"
        assert correlation_id == "GEN-500"

    def test_approve_large_signoff_second_approve_releases_to_pending(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A second `approve` clears the signoff-parked gate to FINALIZE PENDING."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-signoff-2")
        task.signoff = "operator"
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-signoff-2",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        first = approve_ticket("GEN-500", "genhealth")
        assert first["awaiting_signoff"] is True

        second = approve_ticket("GEN-500", "genhealth")

        assert second["awaiting_signoff"] is False
        assert second["from_stage"] == "review"
        assert second["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.FINALIZE

    def test_approve_awaiting_signoff_twice_errors_cleanly(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Approving an already-cleared (now PENDING) ticket raises cleanly."""
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        approve_ticket("GEN-500", "genhealth")  # clears -> PENDING at FINALIZE

        with pytest.raises(
            ApproveGateError, match="BLOCKED_ON_USER or AWAITING_OPERATOR_SIGNOFF"
        ):
            approve_ticket("GEN-500", "genhealth")

    def test_approve_signoff_parked_stage_not_in_pipeline_errors_cleanly(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF ticket whose stage isn't in the client's
        pipeline raises ApproveGateError, not an unhandled ValueError.

        Mirrors the existing BLOCKED_ON_USER arm's `task.stage not in stages`
        guard (dev_queue.py ~:795), which _clear_signoff_gate's caller must
        also apply before calling `_advance_task_pointer` (#990).
        """
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.HARDEN,  # not in the default pipeline stages
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(ApproveGateError, match="not in pipeline"):
            approve_ticket("GEN-500", "genhealth")

    def test_approve_honors_lane_pipeline_stages_override(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A lane's pipeline.stages override, not the client default, governs
        the approve-gate stage check (#2216)."""
        from cw.dev_queue import approve_ticket

        _setup_client_with_pipeline_stages(
            tmp_config_dir,
            tmp_path,
            ["plan", "impl", "review", "finalize"],
            lane="harden-lane",
            lane_stages=["plan", "harden", "review", "finalize"],
        )
        task = _make_blocked_task(
            stage=Stage.HARDEN,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            lane="harden-lane",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is False
        assert result["from_stage"] == "harden"
        assert result["to_stage"] == "review"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_approve_advance_emits_single_stage_changed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Approve→advance emits exactly one task.stage_changed (no double-emit).

        One real stage move (plan→impl via _advance_task_pointer) must produce
        exactly one task.stage_changed with direction=advance (RFC 0008 W1).
        """
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-adv1")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-adv1",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is False
        assert len(events) == 1
        _, payload, corr = events[0]
        assert corr == "GEN-500"
        assert payload["old_stage"] == Stage.PLAN
        assert payload["new_stage"] == Stage.IMPL
        assert payload["direction"] == "advance"

    def test_approve_unreviewed_plan_requeue_emits_no_stage_changed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Sibling to test_approve_advance_emits_single_stage_changed: a
        same-stage requeue (unreviewed plan) is not a real stage move, so it
        must emit no task.stage_changed at all (#968)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-adv2")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-adv2",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        assert events == []

    def test_approve_plan_pending_without_markers_requeues_plan_stage(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unreviewed plan (no tracker comment, no worktree fallback) re-parks
        the row at Stage.PLAN/PENDING instead of advancing to impl -- the
        core #968 fix (ticket option (a))."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-unrev1")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-unrev1",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "plan"
        assert result["to_stage"] == "plan"
        assert result["plan_requeued"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.PLAN
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.stage_base_ref is None

    def test_approve_plan_pending_cw_plan_md_fallback_requeues_or_advances(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tracker fetch returns None; `.cw/plan.md` fallback carries both
        signoff markers -> approve advances to impl (plan_requeued=False)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-fallback1")
        task.worktree_path = tmp_path / "wt"
        (task.worktree_path / ".cw").mkdir(parents=True)
        (task.worktree_path / ".cw" / "plan.md").write_text(
            plan_body(), encoding="utf-8"
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-fallback1",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is False
        assert result["to_stage"] == "impl"

    def test_approve_plan_pending_worktree_without_plan_md_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Tracker fetch returns None; worktree_path is set but `.cw/plan.md`
        does not exist -> the `.cw/plan.md`-fallback's `.exists()` guard fails
        closed and approve re-queues at plan stage (#968)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-noplanmd")
        task.worktree_path = tmp_path / "wt-noplanmd"
        task.worktree_path.mkdir(parents=True)
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-noplanmd",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        assert result["to_stage"] == "plan"

    def test_approve_plan_pending_unclosed_marker_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A plan body whose soundness marker is present but never closed with
        ``-->`` must NOT be treated as reviewed -- regression test for the
        unified predicate (#1567). Before the fix, ``_plan_is_reviewed`` did a
        bare ``marker in body`` check, so an unclosed marker satisfied it and
        approve incorrectly advanced the ticket to impl. Mirrors the unclosed-
        marker fixture in test_reconcile_gate_recipes.py's
        test_unclosed_marker_yields_none."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        unclosed_body = (
            "# Plan\n\n"
            "<!-- plan-spec-reviewed: 2026-07-08 v2 -->\n"
            "<!-- plan-soundness-reviewed: 2026-07-08 v1 unterminated, no close"
        )
        stub_fetch_plan(
            monkeypatch,
            unclosed_body,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-unclosed1")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-unclosed1",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        assert result["to_stage"] == "plan"

    def test_approve_plan_pending_plan_md_read_error_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`.cw/plan.md` exists but is unreadable as text (here: a directory,
        triggering IsADirectoryError, an OSError subclass) -> the read failure
        degrades to "not reviewed" rather than propagating, and approve
        re-queues at plan stage (#968)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-planmderr")
        task.worktree_path = tmp_path / "wt-planmderr"
        (task.worktree_path / ".cw" / "plan.md").mkdir(parents=True)
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-planmderr",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        assert result["to_stage"] == "plan"

    # -- Plan-draft promotion on the direct plan->impl advance (#2342) -------

    def test_approve_plan_pending_promotes_reconciled_draft_to_plan_md(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2342 regression: after a regress-to-plan, the plan stage writes a
        reconciled ``.cw/plan-draft.md`` next to the stale-but-reviewed
        ``.cw/plan.md``. Approving must promote the draft so IMPL's drift gate
        reads the plan the operator actually approved."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-promote1")
        cw_dir = _seed_plan_worktree(
            task,
            tmp_path / "wt-promote1",
            plan=plan_body(),
            draft=_RECONCILED_DRAFT_BODY,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-promote1",
                        last_result={
                            "status": "plan_pending_approval",
                            "plan_draft_fingerprint": _RECONCILED_DRAFT_FINGERPRINT,
                        },
                    )
                ]
            )
        )

        result = approve_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "impl"
        assert result["plan_promoted"] is True
        assert (cw_dir / "plan.md").read_text(
            encoding="utf-8"
        ) == _RECONCILED_DRAFT_BODY
        assert not (cw_dir / "plan-draft.md").exists()

    def test_approve_plan_requeued_path_never_promotes(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unreviewed plan re-parks at PLAN (#968); the draft is not the
        plan-of-record yet, so it must stay a draft."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-promote2")
        cw_dir = _seed_plan_worktree(
            task, tmp_path / "wt-promote2", draft=_RECONCILED_DRAFT_BODY
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-promote2",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        assert result["plan_promoted"] is False
        assert (cw_dir / "plan-draft.md").read_text(
            encoding="utf-8"
        ) == _RECONCILED_DRAFT_BODY
        assert not (cw_dir / "plan.md").exists()

    def test_approve_gate_recipe_plan_reviewed_true_skips_promotion(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The trusted gate-recipe caller passes ``plan_reviewed=True``; its
        auto-adopt path never promotes a draft."""
        from cw.config import save_state
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-promote3")
        cw_dir = _seed_plan_worktree(
            task,
            tmp_path / "wt-promote3",
            plan=plan_body(),
            draft=_RECONCILED_DRAFT_BODY,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-promote3",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth", plan_reviewed=True)

        assert result["to_stage"] == "impl"
        assert result["plan_promoted"] is False
        assert (cw_dir / "plan-draft.md").read_text(
            encoding="utf-8"
        ) == _RECONCILED_DRAFT_BODY
        assert (cw_dir / "plan.md").read_text(encoding="utf-8") == plan_body()

    def test_approve_awaiting_operator_signoff_plan_promoted_false(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The signoff-clearing early return reports plan_promoted=False."""
        from cw.dev_queue import approve_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "finalize"
        assert result["plan_promoted"] is False

    def test_approve_promotion_io_failure_aborts_and_records_nothing(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A draft that cannot be read fails the approve loudly, naming the
        worktree, and leaves the row exactly as it was parked."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-promote4")
        worktree = tmp_path / "wt-promote4"
        cw_dir = _seed_plan_worktree(task, worktree, plan=plan_body())
        (cw_dir / "plan-draft.md").mkdir()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-promote4",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        with pytest.raises(ApproveGateError) as excinfo:
            approve_ticket("GEN-500", "genhealth")

        assert str(worktree) in str(excinfo.value)
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.PLAN
        assert t.session_id == "sess-promote4"
        assert t.plan_approved_at is None
        assert (cw_dir / "plan.md").read_text(encoding="utf-8") == plan_body()

    # -- Ticket-body drift warning (#2311) -----------------------------------

    def _arm_plan_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        session_id: str,
        *,
        draft: str | None = _BODY_EVALUATED_DRAFT,
        plan: str | None = None,
    ) -> TicketTask:
        """Park a PLAN row at plan_pending_approval, seeding its worktree via
        ``_seed_plan_worktree`` when *draft* or *plan* is given. With no
        ``plan``, the plan-of-record is unreviewed and approve re-queues at
        PLAN (#968); with ``plan=plan_body()`` it advances directly."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id=session_id)
        if draft is not None or plan is not None:
            _seed_plan_worktree(
                task, tmp_path / f"wt-{session_id}", plan=plan, draft=draft
            )
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id=session_id,
                        last_result={
                            "status": "plan_pending_approval",
                            "plan_draft_fingerprint": _RECONCILED_DRAFT_FINGERPRINT,
                        },
                    )
                ]
            )
        )
        return task

    def test_approve_plan_requeue_returns_body_drift_warning_on_mismatch(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Edit-then-approve: the live body no longer hashes to the persisted
        body_sha, so approve names the safe requeue sequence -- advisory only,
        the approval still lands."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift1")
        calls = _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        result = approve_ticket("GEN-500", "genhealth")

        warning = result[BODY_DRIFT_WARNING_KEY]
        assert isinstance(warning, str)
        assert "cw dev-queue requeue GEN-500 --client genhealth --stage plan" in warning
        assert _EVALUATED_BODY_SHA[:12] in warning
        assert _EDITED_BODY_SHA[:12] in warning
        assert result["plan_requeued"] is True
        assert result["plan_approved_fingerprint"] == _RECONCILED_DRAFT_FINGERPRINT
        assert calls == [("GEN-500", tmp_path / "ws")]
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.plan_approved_at is not None
        assert t.plan_approved_fingerprint == _RECONCILED_DRAFT_FINGERPRINT

    def test_approve_plan_requeue_no_warning_when_body_unchanged(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift2")
        calls = _stub_fetch_issue_body(monkeypatch, _EVALUATED_TICKET_BODY)

        result = approve_ticket("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert len(calls) == 1

    def test_approve_plan_requeue_no_warning_when_no_persisted_marker(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No persisted body_sha: nothing to compare, so the gh fetch cost is
        never paid."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "sess-drift3",
            draft=_RECONCILED_DRAFT_BODY,
        )
        calls = _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        result = approve_ticket("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert calls == []

    def test_approve_no_warning_on_non_github_tracker(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The check is GitHub-only and fails open on a Linear-tracked client."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift4")
        _write_project_config_yaml(
            tmp_path / "ws", "tracking:\n  primary:\n    system: linear\n"
        )
        calls = _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        result = approve_ticket("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert calls == []

    def test_approve_no_warning_when_worktree_unresolvable(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(
            tmp_config_dir, tmp_path, monkeypatch, "sess-drift5", draft=None
        )
        calls = _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        result = approve_ticket("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert calls == []

    def test_approve_no_warning_when_body_fetch_fails(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed gh fetch fails open: no warning, approval unaffected."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift6")
        calls = _stub_fetch_issue_body(monkeypatch, None)

        result = approve_ticket("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert result["plan_requeued"] is True
        assert len(calls) == 1

    def test_approve_direct_advance_also_checks_body_drift(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate is the PLAN stage, not the re-queue branch: a direct
        plan->impl advance warns too. The persisted body_sha is read before
        promotion moves the draft onto .cw/plan.md."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        self._arm_plan_pending(
            tmp_config_dir, tmp_path, monkeypatch, "sess-drift7", plan=plan_body()
        )
        _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        result = approve_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "impl"
        assert result["plan_promoted"] is True
        warning = result[BODY_DRIFT_WARNING_KEY]
        assert isinstance(warning, str)
        assert "cw dev-queue requeue GEN-500 --client genhealth --stage plan" in warning

    def test_approve_body_drift_warning_key_always_present_on_non_plan_paths(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """REVIEW advance and the signoff-clearing early return both report
        None and never fetch the body."""
        from cw.config import save_state
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        calls = _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-drift8")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-drift8",
                        last_result={"status": "review_pending_approval"},
                    )
                ]
            )
        )
        review_result = approve_ticket("GEN-500", "genhealth")
        assert review_result["to_stage"] == "finalize"
        assert review_result[BODY_DRIFT_WARNING_KEY] is None

        signoff_task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[signoff_task]))
        signoff_result = approve_ticket("GEN-500", "genhealth")
        assert signoff_result["to_stage"] == "finalize"
        assert signoff_result[BODY_DRIFT_WARNING_KEY] is None
        assert calls == []

    def test_approve_gate_recipe_caller_skips_body_drift_check(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the operator's ``cw dev-queue approve`` runs the check: the
        automatic gate-recipe caller never pays a gh fetch under the lock,
        and the audit event's actor would be false for it."""
        from cw.dev_queue import (
            BODY_DRIFT_WARNING_KEY,
            _approve_ticket_locked,
            dev_queue_lock,
        )

        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift9")
        calls = _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert calls == []

    def test_approve_locked_emits_plan_approval_body_drift_warned_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """R1: the warning leaves a durable audit event carrying both hashes
        and the fingerprint this approval stamped; matching or absent
        body_sha emits nothing."""
        from cw.dev_queue import approve_ticket

        events = capture_events(
            "cw.dev_queue.approval",
            OrchestratorEventType.PLAN_APPROVAL_BODY_DRIFT_WARNED,
        )
        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift10")
        _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        approve_ticket("GEN-500", "genhealth")

        assert len(events) == 1
        _etype, payload, correlation_id = events[0]
        assert payload == {
            "ticket_id": "GEN-500",
            "client": "genhealth",
            "persisted_body_sha": _EVALUATED_BODY_SHA,
            "live_body_sha": _EDITED_BODY_SHA,
            "plan_approved_fingerprint": _RECONCILED_DRAFT_FINGERPRINT,
            "actor": "cw dev-queue approve",
        }
        assert correlation_id == "GEN-500"

        events.clear()
        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift11")
        _stub_fetch_issue_body(monkeypatch, _EVALUATED_TICKET_BODY)
        approve_ticket("GEN-500", "genhealth")
        self._arm_plan_pending(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            "sess-drift12",
            draft=_RECONCILED_DRAFT_BODY,
        )
        approve_ticket("GEN-500", "genhealth")
        assert events == []

    @pytest.mark.parametrize("suffix", ["\n", "\r\n", "  \n\n"])
    def test_approve_no_warning_when_body_differs_only_by_trailing_newline(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        suffix: str,
    ) -> None:
        """#2761: the incident shape. Trailing whitespace on the live body is
        never drift, because both sides hash through ``compute_body_sha``."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        events = capture_events(
            "cw.dev_queue.approval",
            OrchestratorEventType.PLAN_APPROVAL_BODY_DRIFT_WARNED,
        )
        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-nl1")
        calls = _stub_fetch_issue_body(monkeypatch, _EVALUATED_TICKET_BODY + suffix)

        result = approve_ticket("GEN-500", "genhealth")

        assert result[BODY_DRIFT_WARNING_KEY] is None
        assert len(calls) == 1
        assert events == []

    def test_approve_still_warns_on_real_edit_with_trailing_newline_noise(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Normalization strips only trailing whitespace: a content edit
        still warns, and the event carries the normalized live sha."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        events = capture_events(
            "cw.dev_queue.approval",
            OrchestratorEventType.PLAN_APPROVAL_BODY_DRIFT_WARNED,
        )
        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-nl2")
        _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY + "\n")

        result = approve_ticket("GEN-500", "genhealth")

        warning = result[BODY_DRIFT_WARNING_KEY]
        assert isinstance(warning, str)
        assert _EDITED_BODY_SHA[:12] in warning
        assert len(events) == 1
        _etype, payload, _correlation_id = events[0]
        assert payload["persisted_body_sha"] == _EVALUATED_BODY_SHA
        assert payload["live_body_sha"] == _EDITED_BODY_SHA

    def test_approve_warns_once_on_legacy_unnormalized_persisted_sha(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression for the #2761 incident: a draft persisted with the old
        hand-computed ``sha256(body + "\\n")`` against a live body with no
        trailing newline still warns. No legacy shim: approve stays advisory
        and the approval lands; the next plan round rewrites the marker."""
        from cw.dev_queue import BODY_DRIFT_WARNING_KEY, approve_ticket

        live_body = "Original ticket body."
        legacy_sha = hashlib.sha256((live_body + "\n").encode("utf-8")).hexdigest()
        legacy_draft = (
            "<!-- plan-stage-scan-round: 1 -->\n"
            "<!-- plan-stage-last-evaluated: operator_comment=none|body_sha="
            + legacy_sha
            + " -->\n"
            + _RECONCILED_DRAFT_BODY
        )
        self._arm_plan_pending(
            tmp_config_dir, tmp_path, monkeypatch, "sess-nl3", draft=legacy_draft
        )
        _stub_fetch_issue_body(monkeypatch, live_body)

        result = approve_ticket("GEN-500", "genhealth")

        warning = result[BODY_DRIFT_WARNING_KEY]
        assert isinstance(warning, str)
        assert legacy_sha[:12] in warning
        assert compute_body_sha(live_body)[:12] in warning
        assert result["plan_requeued"] is True
        assert result["plan_approved_fingerprint"] == _RECONCILED_DRAFT_FINGERPRINT

    def test_body_drift_event_shares_the_promotion_event_actor(self) -> None:
        """Both approve-path audit events name one actor constant."""
        import inspect

        from cw.dev_queue.plan_promotion import (
            DEV_QUEUE_APPROVE_ACTOR,
            promote_plan_draft,
        )

        assert DEV_QUEUE_APPROVE_ACTOR == "cw dev-queue approve"
        actor_default = inspect.signature(promote_plan_draft).parameters["actor"]
        assert actor_default.default is DEV_QUEUE_APPROVE_ACTOR

    @pytest.mark.parametrize("event_error", [OSError, RuntimeError])
    def test_approve_body_drift_event_failure_aborts_with_nothing_persisted(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        event_error: type[Exception],
    ) -> None:
        """Event-first ordering: a failed append aborts before persistence,
        leaving the row parked and the draft unpromoted."""
        from cw.dev_queue import approve_ticket
        from cw.events import record_event as real_record_event
        from cw.exceptions import ApproveGateError

        task = self._arm_plan_pending(
            tmp_config_dir, tmp_path, monkeypatch, "sess-drift13", plan=plan_body()
        )
        _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)
        assert task.worktree_path is not None
        cw_dir = task.worktree_path / ".cw"
        before = load_dev_queue().model_dump()

        def _record(
            etype: OrchestratorEventType,
            payload: dict[str, object] | None = None,
            *,
            correlation_id: str | None = None,
        ) -> None:
            if etype == OrchestratorEventType.PLAN_APPROVAL_BODY_DRIFT_WARNED:
                msg = "events log unwritable"
                raise event_error(msg)
            real_record_event(etype, payload, correlation_id=correlation_id)

        monkeypatch.setattr("cw.dev_queue.approval.record_event", _record)

        with (
            caplog.at_level(logging.ERROR, logger="cw.dev_queue.approval"),
            pytest.raises(ApproveGateError, match="Nothing was recorded") as excinfo,
        ):
            approve_ticket("GEN-500", "genhealth")

        assert isinstance(excinfo.value.__cause__, event_error)
        assert "plan.approval_body_drift_warned" in caplog.text
        assert any(record.exc_info for record in caplog.records)
        assert load_dev_queue().model_dump() == before
        assert (cw_dir / "plan.md").read_text(encoding="utf-8") == plan_body()
        assert (cw_dir / "plan-draft.md").read_text(
            encoding="utf-8"
        ) == _BODY_EVALUATED_DRAFT

    def test_approve_body_drift_save_failure_after_event_leaves_phantom_record(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A save failure after the event leaves the accepted phantom audit
        record while the approval remains unpersisted."""
        from cw.dev_queue import approve_ticket
        from cw.events import read_events

        self._arm_plan_pending(tmp_config_dir, tmp_path, monkeypatch, "sess-drift14")
        _stub_fetch_issue_body(monkeypatch, _EDITED_TICKET_BODY)

        def _raise_save(*_args: object, **_kwargs: object) -> None:
            msg = "queue file unwritable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.approval_audit.save_dev_queue", _raise_save)

        with pytest.raises(OSError, match="queue file unwritable"):
            approve_ticket("GEN-500", "genhealth")

        audit = read_events(
            event_types=[OrchestratorEventType.PLAN_APPROVAL_BODY_DRIFT_WARNED]
        )
        assert len(audit) == 1
        assert audit[0].correlation_id == "GEN-500"
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.plan_approved_at is None
        assert t.plan_approved_fingerprint is None


# ---------------------------------------------------------------------------
# TestApproveScopeDrift — approve_scope_drift_ticket (#2337)
# ---------------------------------------------------------------------------

_APPROVED_HEAD = "0123456789abcdef0123456789abcdef01234567"


class TestApproveScopeDrift:
    """#2337: the operator grants plan_scope_drift growth on the row, bound to
    the branch head, and the ticket re-runs IMPL via a same-stage requeue."""

    def _seed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        head: tuple[str | None, bool] = (_APPROVED_HEAD, True),
        exists: tuple[bool | None, bool] = (None, True),
        status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
        stage: Stage = Stage.IMPL,
        blocked_reason: str = "plan_scope_drift",
        review_feedback: ReviewFeedback | None = None,
        pr_url: str | None = None,
        plan_approved_fingerprint: str | None = None,
    ) -> list[tuple[str, Path | None]]:
        """Persist one parked row and stub the gh HEAD lookup; return its calls."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            status=status, stage=stage, blocked_reason=blocked_reason
        )
        task.stage_base_ref = "base0000"
        task.review_feedback = review_feedback
        task.pr_url = pr_url
        task.plan_approved_fingerprint = plan_approved_fingerprint
        save_dev_queue(DevQueueStore(tasks=[task]))
        calls: list[tuple[str, Path | None]] = []

        def _fake_head(
            branch: str, *, timeout: int = 10, cwd: Path | None = None
        ) -> tuple[str | None, bool]:
            del timeout
            calls.append((branch, cwd))
            return head

        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.branch_head_sha_on_origin", _fake_head
        )
        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.branch_exists_on_origin",
            lambda _branch, **_kwargs: exists,
        )
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: "test-operator"
        )
        return calls

    def test_happy_path_stamps_and_requeues_at_impl(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket

        calls = self._seed(tmp_config_dir, tmp_path, monkeypatch)

        result = approve_scope_drift_ticket(
            "GEN-500", "genhealth", ["src/b.py", "src/a.py"]
        )

        assert result == {
            "from_stage": "impl",
            "to_stage": "impl",
            "ticket_id": "GEN-500",
            "client": "genhealth",
            "extra_files": ["src/a.py", "src/b.py"],
            "approved_head": _APPROVED_HEAD,
            "dropped_review_feedback_sha": None,
        }
        assert calls == [("dev/GEN-500", tmp_path / "ws")]
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.IMPL
        assert t.session_id is None
        assert t.stage_base_ref is None
        assert t.scope_drift_approved_extra_files == ["src/a.py", "src/b.py"]
        assert t.scope_drift_approved_head == _APPROVED_HEAD
        assert t.review_feedback is None

    def test_extra_files_are_deduped_and_sorted(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        result = approve_scope_drift_ticket(
            "GEN-500", "genhealth", ["z.py", "a.py", "z.py", "m.py", "a.py"]
        )

        assert result["extra_files"] == ["a.py", "m.py", "z.py"]
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.scope_drift_approved_extra_files == ["a.py", "m.py", "z.py"]

    @staticmethod
    def _capture_events(
        monkeypatch: pytest.MonkeyPatch,
    ) -> dict[OrchestratorEventType, dict[str, object]]:
        payloads: dict[OrchestratorEventType, dict[str, object]] = {}

        def _record(
            event_type: OrchestratorEventType,
            payload: dict[str, object],
            **_kwargs: object,
        ) -> None:
            payloads[event_type] = payload

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _record)
        return payloads

    def test_stale_review_feedback_is_dropped_when_head_moved_past_it(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3637: feedback pinned to a superseded head is dropped with the grant."""
        from cw.dev_queue import approve_scope_drift_ticket

        stale = "b" * 40
        self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            review_feedback=make_repair_feedback(reviewed_sha=stale),
        )
        store = load_dev_queue()
        next(
            t for t in store.tasks if t.ticket_id == "GEN-500"
        ).red_pr_recovery_sha = stale
        save_dev_queue(store)
        payloads = self._capture_events(monkeypatch)

        result = approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert result["dropped_review_feedback_sha"] == stale
        assert result["approved_head"] == _APPROVED_HEAD
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.review_feedback is None
        assert t.red_pr_recovery_sha is None
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.IMPL
        assert t.scope_drift_approved_head == _APPROVED_HEAD
        assert (
            payloads[OrchestratorEventType.TICKET_APPROVED][
                "dropped_review_feedback_sha"
            ]
            == stale
        )

    def test_review_feedback_kept_when_it_names_the_current_head(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Codex parks before its commit, so feedback still names the head."""
        from cw.dev_queue import approve_scope_drift_ticket

        feedback = make_repair_feedback(reviewed_sha=_APPROVED_HEAD)
        self._seed(tmp_config_dir, tmp_path, monkeypatch, review_feedback=feedback)
        payloads = self._capture_events(monkeypatch)

        result = approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert result["dropped_review_feedback_sha"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.review_feedback == feedback
        assert (
            "dropped_review_feedback_sha"
            not in payloads[OrchestratorEventType.TICKET_APPROVED]
        )

    def test_no_review_feedback_leaves_the_row_and_payload_unchanged(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        payloads = self._capture_events(monkeypatch)

        result = approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert result["dropped_review_feedback_sha"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.review_feedback is None
        assert (
            "dropped_review_feedback_sha"
            not in payloads[OrchestratorEventType.TICKET_APPROVED]
        )

    def test_event_failure_rolls_back_the_dropped_review_feedback(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            review_feedback=make_repair_feedback(reviewed_sha="b" * 40),
        )
        before = load_dev_queue().model_dump()

        def _raise_event(*_args: object, **_kwargs: object) -> None:
            msg = "event inbox unavailable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _raise_event)

        with pytest.raises(OSError, match="event inbox unavailable"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert load_dev_queue().model_dump() == before
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.review_feedback is not None
        assert t.review_feedback.reviewed_sha == "b" * 40

    def test_compensation_event_carries_the_dropped_sha(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            review_feedback=make_repair_feedback(reviewed_sha="b" * 40),
        )
        failure_payloads: list[dict[str, object]] = []

        def _event_then_fail(
            event_type: OrchestratorEventType,
            payload: dict[str, object],
            **_kwargs: object,
        ) -> None:
            if event_type == OrchestratorEventType.TICKET_APPROVED:
                error = "simulated post-write failure"
                raise OSError(error)
            failure_payloads.append(payload)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _event_then_fail)

        with pytest.raises(OSError, match="simulated post-write failure"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert len(failure_payloads) == 1
        approval_payload = failure_payloads[0]["approval_payload"]
        assert isinstance(approval_payload, dict)
        assert approval_payload["dropped_review_feedback_sha"] == "b" * 40

    def test_head_unresolvable_refusal_keeps_the_feedback(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            head=(None, False),
            review_feedback=make_repair_feedback(reviewed_sha="b" * 40),
        )
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="could not resolve"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert load_dev_queue().model_dump() == before

    @pytest.mark.parametrize(
        ("status", "stage", "blocked_reason", "match"),
        [
            (
                QueueItemStatus.PENDING,
                Stage.IMPL,
                "plan_scope_drift",
                "status is 'pending'",
            ),
            (
                QueueItemStatus.BLOCKED_ON_USER,
                Stage.FINALIZE,
                "plan_scope_drift",
                "stage is 'finalize'",
            ),
            (
                QueueItemStatus.BLOCKED_ON_USER,
                Stage.IMPL,
                "impl_failed",
                "blocked_reason is 'impl_failed'",
            ),
        ],
        ids=["not_blocked", "not_impl_stage", "wrong_blocked_reason"],
    )
    def test_rejects_a_row_not_parked_for_plan_scope_drift(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: QueueItemStatus,
        stage: Stage,
        blocked_reason: str,
        match: str,
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        calls = self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            status=status,
            stage=stage,
            blocked_reason=blocked_reason,
        )
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match=match):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert calls == []
        assert load_dev_queue().model_dump() == before

    def test_rejects_empty_extra_files(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        calls = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="no extra files"):
            approve_scope_drift_ticket("GEN-500", "genhealth", [])

        assert calls == []
        assert load_dev_queue().model_dump() == before

    @pytest.mark.parametrize(
        "head",
        [(None, False), (None, True)],
        ids=["gh_unavailable", "gh_no_sha"],
    )
    def test_rejects_when_branch_head_unresolvable_without_mutation(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        head: tuple[str | None, bool],
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        self._seed(tmp_config_dir, tmp_path, monkeypatch, head=head)
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="could not resolve"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert load_dev_queue().model_dump() == before

    def test_event_write_failure_compensates_persisted_approval(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A failed TICKET_APPROVED write must not leave the grant persisted."""
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()

        def _raise_event(*_args: object, **_kwargs: object) -> None:
            msg = "event inbox unavailable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _raise_event)

        with pytest.raises(OSError, match="event inbox unavailable"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert load_dev_queue().model_dump() == before

    def test_written_approval_event_gets_compensating_event_on_failure(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A post-write event failure cannot leave approval audit uncorrected."""
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.models import OrchestratorEventType

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()
        events: list[OrchestratorEventType] = []

        def _event_then_fail(
            event_type: OrchestratorEventType,
            _payload: dict[str, object],
            **_kwargs: object,
        ) -> None:
            events.append(event_type)
            if event_type == OrchestratorEventType.TICKET_APPROVED:
                error = "simulated post-write failure"
                raise OSError(error)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _event_then_fail)

        with pytest.raises(OSError, match="simulated post-write failure"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert events == [
            OrchestratorEventType.TICKET_APPROVED,
            OrchestratorEventType.TICKET_APPROVAL_FAILED,
        ]
        assert load_dev_queue().model_dump() == before

    def test_rollback_failure_writes_recovery_marker_and_alerts_operator(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed restore is durable and operator-visible, not silently masked."""
        from cw.config import dev_queue_file
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.dev_queue.storage import save_dev_queue as real_save_dev_queue
        from cw.models import OrchestratorEventType

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        save_calls = 0

        def _save_with_failed_rollback(store: DevQueueStore) -> None:
            nonlocal save_calls
            save_calls += 1
            if save_calls == 2:
                error = "rollback unavailable"
                raise OSError(error)
            real_save_dev_queue(store)

        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.save_dev_queue", _save_with_failed_rollback
        )

        def _event_then_fail(
            event_type: OrchestratorEventType,
            _payload: dict[str, object],
            **_kwargs: object,
        ) -> None:
            if event_type == OrchestratorEventType.TICKET_APPROVED:
                error = "event unavailable"
                raise OSError(error)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _event_then_fail)

        with (
            caplog.at_level("CRITICAL"),
            pytest.raises(OSError, match="rollback unavailable"),
        ):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        marker = dev_queue_file().with_name("scope-drift-approval-recovery.jsonl")
        assert marker.exists()
        assert '"recovery_required": true' in marker.read_text()
        assert any("rollback failed" in record.message for record in caplog.records)

    def test_compensation_failure_writes_marker_and_alerts_operator(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed compensating event leaves a marker; the rollback still holds."""
        from cw.config import dev_queue_file
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.models import OrchestratorEventType

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()
        events: list[OrchestratorEventType] = []

        def _every_event_fails(
            event_type: OrchestratorEventType,
            _payload: dict[str, object],
            **_kwargs: object,
        ) -> None:
            events.append(event_type)
            error = f"event unavailable: {event_type.value}"
            raise OSError(error)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _every_event_fails)

        with (
            caplog.at_level("CRITICAL"),
            pytest.raises(OSError, match=r"^event unavailable: ticket\.approved$"),
        ):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        assert events == [
            OrchestratorEventType.TICKET_APPROVED,
            OrchestratorEventType.TICKET_APPROVAL_FAILED,
        ]
        marker = dev_queue_file().with_name("scope-drift-approval-recovery.jsonl")
        assert marker.exists()
        marker_text = marker.read_text()
        assert '"rolled_back": true' in marker_text
        assert '"recovery_required": false' in marker_text
        assert any(
            "audit compensation failed" in record.message for record in caplog.records
        )
        assert load_dev_queue().model_dump() == before

    def test_unwritable_recovery_marker_alerts_without_masking_error(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A marker-write failure is logged, never raised over the event error."""
        from cw.config import dev_queue_file
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        def _every_event_fails(*_args: object, **_kwargs: object) -> None:
            error = "event unavailable"
            raise OSError(error)

        def _marker_write_fails(_path: Path, _text: str) -> None:
            error = "marker disk full"
            raise OSError(error)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _every_event_fails)
        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.atomic_write_text", _marker_write_fails
        )

        with (
            caplog.at_level("CRITICAL"),
            pytest.raises(OSError, match=r"^event unavailable$"),
        ):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["a.py"])

        marker = dev_queue_file().with_name("scope-drift-approval-recovery.jsonl")
        assert not marker.exists()
        assert any(
            "could not be persisted" in record.message for record in caplog.records
        )

    def test_records_a_durable_grant_bound_to_row_repo_and_head(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3772: the approval appends a ScopeGrant from its named sources."""
        from cw.config import get_client
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.scope_grants import review_policy_fingerprint

        fingerprint = "f" * 64
        self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            pr_url="https://github.com/acme/widgets/pull/42",
            plan_approved_fingerprint=fingerprint,
        )

        approve_scope_drift_ticket(
            "GEN-500", "genhealth", ["src/b.py", "src/a.py"], repo="acme/widgets"
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert len(t.scope_grants) == 1
        grant = t.scope_grants[0]
        assert grant.client == "genhealth"
        assert grant.ticket_id == "GEN-500"
        assert grant.row_created_at == t.created_at
        assert grant.repo == "acme/widgets"
        assert grant.head == _APPROVED_HEAD
        assert grant.paths == ["src/a.py", "src/b.py"]
        assert grant.actor == "test-operator"
        assert grant.plan_fingerprint == fingerprint
        assert grant.pr_number == 42
        assert grant.policy == review_policy_fingerprint(get_client("genhealth").review)

    def test_regress_into_plan_clears_the_grant_ledger(self) -> None:
        """#3772: a re-plan is the plan-of-record change that drops the ledger."""
        from cw.dev_queue.lifecycle import _stage_regress

        t = _make_blocked_task(
            status=QueueItemStatus.BLOCKED_ON_USER,
            stage=Stage.IMPL,
            blocked_reason="plan_scope_drift",
        )
        t.scope_grants = [
            make_grant(
                client=t.client,
                ticket_id=t.ticket_id,
                row_created_at=t.created_at,
                head=_APPROVED_HEAD,
                paths=["src/a.py"],
            )
        ]

        _stage_regress(t, Stage.PLAN)

        assert t.scope_grants == []

    def test_unresolved_repo_records_an_unbound_grant_without_refusing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#3772: no slug is a recorded, unbound grant (the carry fails closed)."""
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        with caplog.at_level(logging.WARNING, logger="cw.dev_queue.scope_drift"):
            result = approve_scope_drift_ticket("GEN-500", "genhealth", ["src/a.py"])

        assert result["extra_files"] == ["src/a.py"]
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.scope_grants[0].repo is None
        warnings = [
            r
            for r in caplog.records
            if r.name == "cw.dev_queue.scope_drift" and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert "without a repository binding" in warnings[0].getMessage()
        assert "genhealth" in warnings[0].getMessage()

    def test_non_exact_path_is_refused_and_row_untouched(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3772: a glob is refused before any gh lookup; nothing is mutated."""
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        calls = self._seed(tmp_config_dir, tmp_path, monkeypatch)

        with pytest.raises(ApproveGateError, match="glob"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["src/*.py"])

        assert calls == []
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.scope_grants == []
        assert t.scope_drift_approved_extra_files is None

    def test_grant_facts_are_gathered_while_no_queue_lock_is_held(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3772 / ADR-0019: the operator-login ``gh`` read runs before the lock."""
        from cw._lock_guard import held_locks
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        held_at_gather: list[tuple[str, ...]] = []

        def _login() -> str:
            held_at_gather.append(tuple(lock.name for lock in held_locks()))
            return "test-operator"

        monkeypatch.setattr("cw.operator_identity.cached_gh_login", _login)

        approve_scope_drift_ticket("GEN-500", "genhealth", ["src/a.py"])

        assert held_at_gather == [()]

    def test_gather_never_raises_for_an_unknown_client(self) -> None:
        from cw.dev_queue.scope_drift import gather_grant_facts

        assert gather_grant_facts("no-such-client-3772", "acme/widgets") is None

    def test_unknown_client_still_raises(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unknown client is refused (at row resolution), never half-approved."""
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import CwError

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        with pytest.raises(CwError):
            approve_scope_drift_ticket("GEN-500", "no-such-client-3772", ["a.py"])

    def test_unresolvable_grant_facts_fall_back_to_an_unbound_grant(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``gather_grant_facts`` returning ``None`` still approves, unbound.

        The locked body rebuilds the facts: no repo, an empty actor, and the
        policy fingerprint of the (valid) client's review config.
        """
        from cw.config import get_client
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.scope_grants import review_policy_fingerprint

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        def _login_lookup_fails(*_args: object, **_kwargs: object) -> str:
            error = "gh login lookup unavailable"
            raise OSError(error)

        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.resolve_actor_or_empty", _login_lookup_fails
        )

        result = approve_scope_drift_ticket(
            "GEN-500", "genhealth", ["src/a.py"], repo="acme/widgets"
        )

        assert result["extra_files"] == ["src/a.py"]
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        grant = t.scope_grants[0]
        assert grant.actor == ""
        assert grant.repo is None
        assert grant.policy == review_policy_fingerprint(get_client("genhealth").review)

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"stage": Stage.REVIEW}, "stage is"),
            ({"blocked_reason": "tool_denied"}, "blocked_reason is"),
            ({"status": QueueItemStatus.PENDING}, "status is"),
        ],
        ids=["wrong_stage", "wrong_reason", "wrong_status"],
    )
    def test_row_state_refusal_wins_over_the_exact_path_refusal(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: _ScopeDriftSeed,
        match: str,
    ) -> None:
        """Precedence (#3772): status, stage, reason, empty list, then exact paths."""
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        calls = self._seed(tmp_config_dir, tmp_path, monkeypatch, **kwargs)
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match=match):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["src/*.py"])

        assert calls == []
        assert load_dev_queue().model_dump() == before

    def test_empty_list_wins_over_the_exact_path_refusal(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        with pytest.raises(ApproveGateError, match="no extra files"):
            approve_scope_drift_ticket("GEN-500", "genhealth", [])

    def test_invalid_path_is_refused_before_the_gh_head_lookup(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unresolvable head must not mask the path refusal: no gh call at all."""
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        calls = self._seed(tmp_config_dir, tmp_path, monkeypatch, head=(None, False))
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="glob"):
            approve_scope_drift_ticket("GEN-500", "genhealth", ["src/*.py"])

        assert calls == []
        assert load_dev_queue().model_dump() == before

    def test_event_failure_rolls_back_the_grant_ledger(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3772: the ledger append sits after the snapshot, so rollback covers it."""
        from cw.dev_queue import approve_scope_drift_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()

        def _raise_event(*_args: object, **_kwargs: object) -> None:
            msg = "event inbox unavailable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.scope_drift.record_event", _raise_event)

        with pytest.raises(OSError, match="event inbox unavailable"):
            approve_scope_drift_ticket(
                "GEN-500", "genhealth", ["a.py"], repo="acme/widgets"
            )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.scope_grants == []
        assert load_dev_queue().model_dump() == before


# ---------------------------------------------------------------------------
# TestApproveMustFixOverride — approve_must_fix_override_ticket (#2205)
# ---------------------------------------------------------------------------

_REVIEWED_SHA = "fedcba9876543210fedcba9876543210fedcba98"


def _must_fix_override() -> MustFixOverride:
    return MustFixOverride(
        actor="octocat",
        reason="ship it",
        reviewed_sha=_REVIEWED_SHA,
        finding_ids=[("src/a.py", "bug here")],
        recorded_at=datetime(2026, 9, 25, tzinfo=UTC),
    )


def _stamp_review_record(task: TicketTask) -> None:
    """Give *task* a recorded operator review approval (#2767, v48)."""
    task.review_approved_at = datetime(2026, 10, 25, tzinfo=UTC)
    task.review_approver_kind = "operator"
    task.review_approved_sha = _REVIEWED_SHA


def _assert_no_review_record(task: TicketTask) -> None:
    assert task.review_approved_at is None
    assert task.review_approver_kind is None
    assert task.review_approved_sha is None


_GEN_REVIEW_RERUN = (
    "Re-run review to produce a current verdict:"
    " `cw dev-queue requeue GEN-500 -c genhealth --stage review`."
)


def _assert_names_review_rerun(msg: str) -> None:
    """#2692: a verdict refusal names the review re-run, never the finalize jump."""
    assert msg.endswith(f" {_GEN_REVIEW_RERUN}")
    assert "--stage finalize" not in msg
    assert "--override-must-fix" not in msg


class TestReviewApprovalPrimitive:
    """#2779: the single stamping primitive and its event snapshot."""

    def test_record_snapshot_clear_round_trip(self) -> None:
        from cw.dev_queue.lifecycle import (
            _clear_review_approval,
            _record_review_approval,
            _review_approval_snapshot,
        )

        task = _make_blocked_task()
        empty = {"approved_at": None, "approver_kind": None, "reviewed_sha": None}
        assert _review_approval_snapshot(task) == empty
        at = datetime(2026, 11, 8, 9, 30, tzinfo=UTC)
        _record_review_approval(task, "recipe", _REVIEWED_SHA, at)
        assert _review_approval_snapshot(task) == {
            "approved_at": "2026-11-08T09:30:00+00:00",
            "approver_kind": "recipe",
            "reviewed_sha": _REVIEWED_SHA,
        }
        _clear_review_approval(task, path="stage_regress")
        assert _review_approval_snapshot(task) == empty


class TestApproveMustFixOverride:
    """#2205: the operator records a durable, audited override of a codex
    MUST_FIX park, bound to the verdict's reviewed_sha and finding identities.
    The row is stamped only -- never moved."""

    def _seed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
        blocked_reason: str | None = "codex_must_fix_findings",
        must_fix: tuple[tuple[str, str], ...] = (
            ("src/b.py", "Leak of 3 handles at line 40"),
            ("src/a.py", "Bug  here"),
        ),
        verdict_ticket_id: str = "GEN-500",
        write_verdict: bool = True,
        login: str | None = "octocat",
        clean: bool = False,
    ) -> tuple[Path, list[CapturedEvent]]:
        """Persist one parked row with a verdict in its worktree; capture events.

        *clean* configures the client with ``review.convergence: clean``.
        """
        from tests._shared.review_builders import (
            _make_finding,
            write_review_verdict_envelope,
        )

        _write_client_yaml(
            tmp_config_dir,
            tmp_path,
            extra={"review": {"convergence": "clean"}} if clean else None,
        )
        worktree = tmp_path / "wt-must-fix"
        worktree.mkdir()
        task = _make_blocked_task(
            status=status, stage=Stage.REVIEW, blocked_reason=blocked_reason
        )
        task.worktree_path = worktree
        save_dev_queue(DevQueueStore(tasks=[task]))
        verdict_path = worktree / ".claude" / "review-verdict.json"
        if write_verdict:
            verdict_path = write_review_verdict_envelope(
                worktree,
                ticket_id=verdict_ticket_id,
                reviewed_sha=_REVIEWED_SHA,
                must_fix=[
                    _make_finding(file=file, summary=summary)
                    for file, summary in must_fix
                ],
            )
        monkeypatch.setattr("cw.operator_identity.cached_gh_login", lambda: login)
        events: list[CapturedEvent] = []

        def _capture(
            event_type: OrchestratorEventType,
            payload: dict[str, object],
            *,
            correlation_id: str | None = None,
        ) -> None:
            events.append((event_type, dict(payload), correlation_id))

        monkeypatch.setattr("cw.dev_queue.must_fix_override.record_event", _capture)
        return verdict_path, events

    @freeze_time("2026-09-25 12:00:00")
    def test_happy_path_stamps_override_and_leaves_row_parked(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)

        result = approve_must_fix_override_ticket(
            "GEN-500", "genhealth", "  shipping; follow-up #9999  "
        )

        expected_ids = [("src/a.py", "bug here"), ("src/b.py", "leak of N handles")]
        assert result == {
            "ticket_id": "GEN-500",
            "client": "genhealth",
            "stage": "review",
            "actor": "octocat",
            "reviewed_sha": _REVIEWED_SHA,
            "finding_ids": expected_ids,
        }
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.REVIEW
        assert t.blocked_reason == "codex_must_fix_findings"
        assert t.must_fix_override == MustFixOverride(
            actor="octocat",
            reason="shipping; follow-up #9999",
            reviewed_sha=_REVIEWED_SHA,
            finding_ids=expected_ids,
            recorded_at=datetime(2026, 9, 25, 12, 0, tzinfo=UTC),
        )
        # #2779: the override also stamps the large-tier review approval,
        # bound to the verdict's reviewed commit with the override's time.
        assert t.review_approver_kind == "operator"
        assert t.review_approved_sha == _REVIEWED_SHA
        assert t.review_approved_at == t.must_fix_override.recorded_at
        assert events == [
            (
                OrchestratorEventType.TICKET_APPROVED,
                {
                    "ticket_id": "GEN-500",
                    "client": "genhealth",
                    "from_stage": "review",
                    "to_stage": "review",
                    "actor": "octocat",
                    "reason": "shipping; follow-up #9999",
                    "reviewed_sha": _REVIEWED_SHA,
                    "finding_ids": [list(pair) for pair in expected_ids],
                    "review_approver_kind": "operator",
                    "review_approval_before": {
                        "approved_at": None,
                        "approver_kind": None,
                        "reviewed_sha": None,
                    },
                    "review_approval_after": {
                        "approved_at": "2026-09-25T12:00:00+00:00",
                        "approver_kind": "operator",
                        "reviewed_sha": _REVIEWED_SHA,
                    },
                },
                "GEN-500",
            )
        ]

    def test_second_override_restamps_the_review_approval(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        with freeze_time("2026-09-25 12:00:00"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "first")
        with freeze_time("2026-09-26 12:00:00"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "second")

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.review_approved_at == datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
        assert t.review_approved_sha == _REVIEWED_SHA
        before = events[1][1]["review_approval_before"]
        assert isinstance(before, dict)
        assert before["approved_at"] == "2026-09-25T12:00:00+00:00"

    def test_review_requeue_clears_override_and_approval(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket, requeue_ticket
        from cw.native_daemon import FakeNativeDaemonClient

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        requeue_ticket(
            "GEN-500", "genhealth", "review", native_daemon=FakeNativeDaemonClient()
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.must_fix_override is None
        _assert_no_review_record(t)

    def test_finalize_requeue_keeps_override_and_approval(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket, requeue_ticket
        from cw.native_daemon import FakeNativeDaemonClient

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        requeue_ticket(
            "GEN-500", "genhealth", "finalize", native_daemon=FakeNativeDaemonClient()
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.must_fix_override is not None
        assert t.review_approver_kind == "operator"
        assert t.review_approved_sha == _REVIEWED_SHA

    def test_non_review_regress_clears_approval_keeps_override(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R7: override-without-approval is the pre-#2779 shape, accepted."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.dev_queue.lifecycle import _stage_regress

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        _stage_regress(t, Stage.IMPL)

        assert t.must_fix_override is not None
        _assert_no_review_record(t)

    def test_finding_ids_are_deduped(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            must_fix=(("src/a.py", "Bug here"), ("src/a.py", "bug   HERE")),
        )

        result = approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert result["finding_ids"] == [("src/a.py", "bug here")]

    def test_unresolvable_operator_login_records_empty_actor(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch, login=None)

        with caplog.at_level("WARNING"):
            result = approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert result["actor"] == ""
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.must_fix_override is not None
        assert t.must_fix_override.actor == ""
        assert any("operator login" in r.message for r in caplog.records)

    def test_rerun_overwrites_the_prior_record(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Newest wins: a second override on the same park replaces the first
        rather than stacking."""
        from cw.dev_queue import approve_must_fix_override_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        approve_must_fix_override_ticket("GEN-500", "genhealth", "first")
        approve_must_fix_override_ticket("GEN-500", "genhealth", "second")

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.must_fix_override is not None
        assert t.must_fix_override.reason == "second"

    @pytest.mark.parametrize(
        ("status", "blocked_reason", "match"),
        [
            (
                QueueItemStatus.PENDING,
                "codex_must_fix_findings",
                "status is 'pending'",
            ),
            (
                QueueItemStatus.BLOCKED_ON_USER,
                "plan_scope_drift",
                "blocked_reason is 'plan_scope_drift'",
            ),
            (
                QueueItemStatus.BLOCKED_ON_USER,
                None,
                "blocked_reason is None",
            ),
        ],
        ids=["not_blocked", "scope_drift_park", "no_blocked_reason"],
    )
    def test_rejects_a_row_not_parked_for_codex_must_fix(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: QueueItemStatus,
        blocked_reason: str | None,
        match: str,
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        _, events = self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            status=status,
            blocked_reason=blocked_reason,
        )
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match=match):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert events == []
        assert load_dev_queue().model_dump() == before

    @pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
    def test_rejects_blank_reason(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        reason: str,
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="--reason"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", reason)

        assert events == []
        assert load_dev_queue().model_dump() == before

    def test_rejects_missing_verdict_file(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        verdict_path, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, write_verdict=False
        )
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="could not read") as excinfo:
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert str(verdict_path) in str(excinfo.value)
        assert str(excinfo.value).endswith(f" {_GEN_REVIEW_RERUN}")
        assert events == []
        assert load_dev_queue().model_dump() == before

    @pytest.mark.parametrize(
        "body",
        ["not json", '{"ticket_id": "GEN-500"}', '{"verdict": {}}'],
        ids=["not_json", "no_verdict", "no_ticket_id"],
    )
    def test_rejects_unparseable_verdict(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        body: str,
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        verdict_path, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        verdict_path.write_text(body, encoding="utf-8")
        before = load_dev_queue().model_dump()

        with pytest.raises(
            ApproveGateError, match="not a valid review verdict"
        ) as excinfo:
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        _assert_names_review_rerun(str(excinfo.value))

        assert events == []
        assert load_dev_queue().model_dump() == before

    def test_rejects_foreign_verdict(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verdict owned by another ticket is not this park's verdict."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        _, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, verdict_ticket_id="GEN-999"
        )
        before = load_dev_queue().model_dump()

        with pytest.raises(
            ApproveGateError, match="belongs to ticket 'GEN-999'"
        ) as excinfo:
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        _assert_names_review_rerun(str(excinfo.value))

        assert events == []
        assert load_dev_queue().model_dump() == before

    def test_rejects_non_blocking_verdict(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch, must_fix=())
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="not blocking") as excinfo:
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        _assert_names_review_rerun(str(excinfo.value))

        assert events == []
        assert load_dev_queue().model_dump() == before

    def test_rejects_unfingerprintable_finding(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail closed: a no-diff-anchor MUST_FIX has no identity to bind, so
        the override refuses rather than silently leaving it uncovered."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        _, events = self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            must_fix=(("src/a.py", "Bug here"), ("N/A", "Missing follow-up")),
        )
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="Missing follow-up") as excinfo:
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        _assert_names_review_rerun(str(excinfo.value))

        assert events == []
        assert load_dev_queue().model_dump() == before

    def test_rejects_when_worktree_unresolvable(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        store = load_dev_queue()
        store.tasks[0].worktree_path = None
        save_dev_queue(store)
        before = load_dev_queue().model_dump()

        with pytest.raises(ApproveGateError, match="worktree"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert events == []
        assert load_dev_queue().model_dump() == before

    def test_event_failure_leaves_row_unstamped(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Event-first ordering: an audit write that fails means no override
        was recorded, so FINALIZE keeps blocking."""
        from cw.dev_queue import approve_must_fix_override_ticket

        self._seed(tmp_config_dir, tmp_path, monkeypatch)
        before = load_dev_queue().model_dump()

        def _raise(*_args: object, **_kwargs: object) -> None:
            msg = "event inbox unavailable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.must_fix_override.record_event", _raise)

        with pytest.raises(OSError, match="event inbox unavailable"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert load_dev_queue().model_dump() == before
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        _assert_no_review_record(t)

    def test_save_failure_after_event_is_logged_and_raised(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)

        def _fail_save(_store: DevQueueStore) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.must_fix_override.save_dev_queue", _fail_save)

        with caplog.at_level("ERROR"), pytest.raises(OSError, match="disk full"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert len(events) == 1
        assert any("GEN-500" in r.message for r in caplog.records)
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.must_fix_override is None

    # -- #2791 G3: a clean-mode client needs a converged ledger ------------

    def _assert_refused(
        self, events: list[CapturedEvent], before: dict[str, object], match: str
    ) -> str:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        with pytest.raises(ApproveGateError, match=match) as excinfo:
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        assert events == []
        assert load_dev_queue().model_dump() == before
        message = str(excinfo.value)
        assert "requeue GEN-500 -c genhealth --stage review" in message
        assert "cw review settle" not in message
        return message

    def test_clean_client_without_a_ledger_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, events = self._seed(tmp_config_dir, tmp_path, monkeypatch, clean=True)
        message = self._assert_refused(
            events, load_dev_queue().model_dump(), "no convergence ledger"
        )
        assert "before any ledger was written" in message
        assert "review.convergence: blocking" in message

    def test_clean_client_with_an_unreadable_ledger_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        verdict_path, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, clean=True
        )
        ledger_path = verdict_path.parent.parent / ".cw" / "review-convergence.json"
        ledger_path.parent.mkdir(parents=True)
        ledger_path.write_text("{not json", encoding="utf-8")
        self._assert_refused(
            events, load_dev_queue().model_dump(), "could not read the convergence"
        )

    def test_clean_client_with_another_tickets_ledger_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._review_convergence_helpers import confirmed_ledger, write_ledger

        verdict_path, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, clean=True
        )
        write_ledger(
            verdict_path.parent.parent,
            confirmed_ledger().model_copy(update={"ticket_id": "GEN-1"}),
        )
        self._assert_refused(
            events, load_dev_queue().model_dump(), "belongs to ticket 'GEN-1'"
        )

    def test_clean_client_with_a_non_converged_ledger_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._review_convergence_helpers import (
            ledger_with_rounds,
            round_finding,
            write_ledger,
        )

        verdict_path, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, clean=True
        )
        write_ledger(
            verdict_path.parent.parent,
            ledger_with_rounds([round_finding()], ticket_id="GEN-500"),
        )
        message = self._assert_refused(
            events, load_dev_queue().model_dump(), "'in_progress', not converged"
        )
        assert "cw review converge operator-settle" in message
        # #2807: the settle-then-requeue exit is not limited to a stopped
        # ledger, and the feedback loop is named.
        assert "For a stopped ledger" not in message
        assert "an override does not converge it" in message
        assert "Claude confirm finding in the ledger's fix memory" in message
        assert "`review.confirm_reentry`" in message

    def test_clean_client_with_a_converged_ledger_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from tests._review_convergence_helpers import confirmed_ledger, write_ledger

        verdict_path, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, clean=True
        )
        write_ledger(
            verdict_path.parent.parent,
            confirmed_ledger(sha=_REVIEWED_SHA).model_copy(
                update={"ticket_id": "GEN-500"}
            ),
        )
        result = approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        assert result["reviewed_sha"] == _REVIEWED_SHA
        assert len(events) == 1

    def test_clean_client_with_a_ledger_converged_at_another_tip_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from tests._review_convergence_helpers import confirmed_ledger, write_ledger

        verdict_path, events = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, clean=True
        )
        stale = confirmed_ledger(sha="1111111111111111111111111111111111111111")
        write_ledger(
            verdict_path.parent.parent,
            stale.model_copy(update={"ticket_id": "GEN-500"}),
        )
        message = self._assert_refused(
            events, load_dev_queue().model_dump(), "converged at '1111"
        )
        assert _REVIEWED_SHA in message
        assert "verify-tip would still park" in message

    @pytest.mark.parametrize("with_ledger", [False, True])
    def test_blocking_client_ignores_the_ledger(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        with_ledger: bool,
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from tests._review_convergence_helpers import (
            ledger_with_rounds,
            round_finding,
            write_ledger,
        )

        verdict_path, events = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        if with_ledger:
            write_ledger(
                verdict_path.parent.parent,
                ledger_with_rounds([round_finding()], ticket_id="GEN-500"),
            )
        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        assert len(events) == 1

    # -- #2834: an override of a dirty Claude confirm round converges it ----

    @staticmethod
    def _confirm_verdict() -> ReviewVerdict:
        from tests._review_convergence_helpers import consolidated_verdict

        return consolidated_verdict(
            accepted=[("MUST_FIX", "Leak one"), ("MUST_FIX", "Leak two")],
            sha=_REVIEWED_SHA,
        )

    def _seed_confirm_park(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        **seed: Any,
    ) -> tuple[Path, ReviewVerdict, list[CapturedEvent]]:
        """A clean-mode park whose verdict file is the confirm round's verdict."""
        verdict = self._confirm_verdict()
        seed.setdefault("clean", True)
        verdict_path, events = self._seed(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            must_fix=tuple((f.file, f.summary) for f in verdict.must_fix),
            **seed,
        )
        return verdict_path.parent.parent, verdict, events

    @staticmethod
    def _dirty_confirm(worktree: Path, verdict: ReviewVerdict) -> ConvergenceLedger:
        from tests._review_convergence_helpers import dirty_confirm_ledger

        return dirty_confirm_ledger(
            worktree,
            verdict,
            ticket_id="GEN-500",
            loop_sha=_REVIEWED_SHA,
            confirm_sha=_REVIEWED_SHA,
            fork_point="fork0001",
        )

    @staticmethod
    def _ledger_bytes(worktree: Path) -> bytes:
        from cw.review_convergence import LEDGER_RELATIVE_PATH

        return (worktree / LEDGER_RELATIVE_PATH).read_bytes()

    @staticmethod
    def _on_disk(worktree: Path) -> ConvergenceLedger:
        from cw.review_convergence import LEDGER_RELATIVE_PATH, load_ledger

        ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
        assert ledger is not None
        return ledger

    @freeze_time("2026-09-25 12:00:00")
    def test_clean_client_override_converges_a_dirty_confirm_round(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.review_convergence import evaluate_tip, finding_identity

        worktree, verdict, events = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        before = self._dirty_confirm(worktree, verdict)
        confirm_round = before.rounds[-1].round

        result = approve_must_fix_override_ticket(
            "GEN-500", "genhealth", "  accepted risk; follow-up #9999  "
        )

        assert result["ledger_overridden_round"] == confirm_round
        ledger = self._on_disk(worktree)
        assert ledger.status == "converged"
        assert ledger.last_clean_sha == _REVIEWED_SHA
        assert ledger.rounds[-1].clean is True
        assert ledger.rounds[-1].new_accepted == before.rounds[-1].new_accepted
        identities = [
            finding_identity("MUST_FIX", f.file, f.summary) for f in verdict.must_fix
        ]
        [override] = ledger.confirm_overrides
        assert override.actor == "octocat"
        assert override.reason == "accepted risk; follow-up #9999"
        assert override.prior_status == "in_progress"
        assert override.identities == identities
        stamp = "2026-09-25T12:00:00Z"
        assert override.at == stamp
        settled = [e for e in ledger.settled if e.origin == "operator"]
        assert [e.identity for e in settled] == identities
        assert {(e.outcome, e.round, e.settled_at) for e in settled} == {
            ("defer", confirm_round, stamp)
        }
        tip = evaluate_tip(ledger, head_sha=_REVIEWED_SHA, origin_tip_sha=_REVIEWED_SHA)
        assert tip.decision == "accepted"
        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert task.must_fix_override is not None
        assert task.must_fix_override.recorded_at == datetime(
            2026, 9, 25, 12, 0, tzinfo=UTC
        )
        kinds = [event[0] for event in events]
        assert kinds == [
            OrchestratorEventType.TICKET_APPROVED,
            OrchestratorEventType.REVIEW_FINDING_SETTLED,
            OrchestratorEventType.REVIEW_FINDING_SETTLED,
        ]
        assert events[0][1]["ledger_override"] == {
            "round": confirm_round,
            "prior_status": "in_progress",
            "prior_stop_reason": None,
            "identities": [i.audit_key() for i in identities],
        }
        for (_, payload, correlation), identity in zip(
            events[1:], identities, strict=True
        ):
            assert correlation == "GEN-500"
            assert payload["key"] == identity.audit_key()
            assert payload["outcome"] == "DEFERRED"
            assert payload["actor"] == "octocat"
            assert payload["recorded_at"] == stamp
            assert payload["reviewed_sha"] == _REVIEWED_SHA

    @pytest.mark.parametrize("reason", ["max_cycles", "oscillation", "operator_action"])
    def test_clean_client_override_converges_a_stopped_confirm_round(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        reason: str,
    ) -> None:
        """``max_cycles`` records no stop identity: the regression the earlier
        ledger-memory guard would have refused."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.review_convergence import save_round_verdict
        from tests._review_convergence_helpers import (
            round_finding,
            stopped_confirm_ledger,
            write_ledger,
        )

        worktree, verdict, _ = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        extra: _FindingExtra = (
            {"outcome": "operator_action", "rationale": "needs an operator"}
            if reason == "operator_action"
            else {}
        )
        findings = [
            round_finding(file=f.file, summary=f.summary, **extra)
            for f in verdict.must_fix
        ]
        ledger = stopped_confirm_ledger(
            reason, findings, sha=_REVIEWED_SHA, ticket_id="GEN-500"
        )
        path = write_ledger(worktree, ledger)
        save_round_verdict(path, ledger.rounds[-1].round, verdict)

        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        converged = self._on_disk(worktree)
        assert converged.status == "converged"
        assert converged.stop_reason is None
        assert converged.confirm_overrides[0].prior_stop_reason == reason

    @staticmethod
    def _loop_last(worktree: Path, verdict: ReviewVerdict) -> None:
        from tests._review_convergence_helpers import (
            ledger_with_rounds,
            round_finding,
            write_ledger,
        )

        findings = [
            round_finding(file=f.file, summary=f.summary) for f in verdict.must_fix
        ]
        write_ledger(
            worktree,
            ledger_with_rounds(findings, shas=[_REVIEWED_SHA], ticket_id="GEN-500"),
        )

    @staticmethod
    def _delta_last(worktree: Path, verdict: ReviewVerdict) -> None:
        from cw.review_convergence import record_delta_round, save_round_verdict
        from tests._review_convergence_helpers import (
            NOW,
            ROSTER,
            confirmed_ledger,
            round_finding,
            write_ledger,
        )

        converged = confirmed_ledger(sha="c" * 40, confirm="codex", ticket_id="GEN-500")
        ledger, report = record_delta_round(
            converged,
            backend="codex",
            reviewed_sha=_REVIEWED_SHA,
            findings=[
                round_finding(file=f.file, summary=f.summary) for f in verdict.must_fix
            ],
            roster=ROSTER,
            now=NOW,
        )
        path = write_ledger(worktree, ledger)
        save_round_verdict(path, report.round, verdict)

    @staticmethod
    def _stopped_loop_last(worktree: Path, verdict: ReviewVerdict) -> None:
        from tests._review_convergence_helpers import stopped_ledger, write_ledger

        del verdict
        ledger = stopped_ledger("no_progress", sha=_REVIEWED_SHA)
        write_ledger(worktree, ledger.model_copy(update={"ticket_id": "GEN-500"}))

    @staticmethod
    def _other_sha_confirm(worktree: Path, verdict: ReviewVerdict) -> None:
        from tests._review_convergence_helpers import dirty_confirm_ledger

        other = "1" * 40
        dirty_confirm_ledger(
            worktree,
            verdict,
            ticket_id="GEN-500",
            loop_sha=other,
            confirm_sha=other,
            fork_point="fork0001",
        )

    @classmethod
    def _round_verdict_missing(cls, worktree: Path, verdict: ReviewVerdict) -> None:
        from cw.review_convergence import LEDGER_RELATIVE_PATH, round_verdict_path

        ledger = cls._dirty_confirm(worktree, verdict)
        round_verdict_path(
            worktree / LEDGER_RELATIVE_PATH, ledger.rounds[-1].round
        ).unlink()

    @classmethod
    def _round_verdict_short(cls, worktree: Path, verdict: ReviewVerdict) -> None:
        from cw.review_convergence import LEDGER_RELATIVE_PATH, save_round_verdict
        from tests._review_convergence_helpers import consolidated_verdict

        ledger = cls._dirty_confirm(worktree, verdict)
        save_round_verdict(
            worktree / LEDGER_RELATIVE_PATH,
            ledger.rounds[-1].round,
            consolidated_verdict(
                accepted=[("MUST_FIX", "Leak one")], sha=_REVIEWED_SHA
            ),
        )

    @classmethod
    def _non_deferrable(cls, worktree: Path, verdict: ReviewVerdict) -> None:
        from tests._shared.review_builders import (
            _make_finding,
            write_review_verdict_envelope,
        )

        cls._dirty_confirm(worktree, verdict)
        write_review_verdict_envelope(
            worktree,
            ticket_id="GEN-500",
            reviewed_sha=_REVIEWED_SHA,
            must_fix=[
                _make_finding(file=f.file, summary=f.summary, rule_id="coverage.x")
                for f in verdict.must_fix
            ],
        )

    @classmethod
    def _unrecorded_identity(cls, worktree: Path, verdict: ReviewVerdict) -> None:
        from tests._shared.review_builders import (
            _make_finding,
            write_review_verdict_envelope,
        )

        cls._dirty_confirm(worktree, verdict)
        write_review_verdict_envelope(
            worktree,
            ticket_id="GEN-500",
            reviewed_sha=_REVIEWED_SHA,
            must_fix=[
                *verdict.must_fix,
                _make_finding(file="src/cw/foo.py", summary="Never raised"),
            ],
        )

    @pytest.mark.parametrize(
        "build",
        [
            "_loop_last",
            "_delta_last",
            "_other_sha_confirm",
            "_round_verdict_missing",
            "_round_verdict_short",
            "_stopped_loop_last",
            "_non_deferrable",
            "_unrecorded_identity",
        ],
    )
    def test_clean_client_override_outside_a_dirty_confirm_round_is_refused(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        build: str,
    ) -> None:
        worktree, verdict, events = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        getattr(self, build)(worktree, verdict)
        ledger_before = self._ledger_bytes(worktree)

        message = self._assert_refused(
            events, load_dev_queue().model_dump(), "not converged"
        )

        assert self._ledger_bytes(worktree) == ledger_before
        assert "an override does not converge it" in message
        assert "dirty Claude confirm round at the overridden commit" in message
        assert "cw review converge operator-settle" in message

    def test_override_with_an_unresolved_login_stores_an_empty_actor(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        worktree, verdict, events = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch, login=None
        )
        self._dirty_confirm(worktree, verdict)

        result = approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert result["actor"] == ""
        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert task.must_fix_override is not None
        assert task.must_fix_override.actor == ""
        ledger = self._on_disk(worktree)
        assert ledger.confirm_overrides[0].actor == ""
        assert {e.actor for e in ledger.settled if e.origin == "operator"} == {""}
        assert {event[1]["actor"] for event in events[1:]} == {""}

    def test_blocking_client_leaves_a_dirty_confirm_ledger_alone(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        worktree, verdict, events = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch, clean=False
        )
        self._dirty_confirm(worktree, verdict)
        ledger_before = self._ledger_bytes(worktree)

        result = approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert "ledger_overridden_round" not in result
        assert self._ledger_bytes(worktree) == ledger_before
        assert len(events) == 1
        assert "ledger_override" not in events[0][1]

    def test_override_rerun_takes_the_converged_path(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        worktree, verdict, events = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        self._dirty_confirm(worktree, verdict)
        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        converged = self._ledger_bytes(worktree)
        events.clear()

        def _engine(*_args: object, **_kwargs: object) -> None:
            msg = "the engine must not run on a converged ledger"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.must_fix_override.override_confirm_round", _engine
        )
        result = approve_must_fix_override_ticket("GEN-500", "genhealth", "again")

        assert "ledger_overridden_round" not in result
        assert self._ledger_bytes(worktree) == converged
        assert len(self._on_disk(worktree).confirm_overrides) == 1
        assert [event[0] for event in events] == [OrchestratorEventType.TICKET_APPROVED]

    def test_ledger_save_failure_is_logged_and_a_rerun_completes_it(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Fail-closed: the row carries the override while the ledger stays
        unconverged (verify-tip still parks); rerunning the command finishes."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.review_convergence import save_ledger

        worktree, verdict, _ = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        self._dirty_confirm(worktree, verdict)
        ledger_before = self._ledger_bytes(worktree)

        def _fail(*_args: object, **_kwargs: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.must_fix_override.save_ledger", _fail)
        with caplog.at_level("ERROR"), pytest.raises(OSError, match="disk full"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert any(
            r.levelno == logging.ERROR and "rerun" in r.getMessage()
            for r in caplog.records
        )
        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert task.must_fix_override is not None
        assert self._ledger_bytes(worktree) == ledger_before

        monkeypatch.setattr("cw.dev_queue.must_fix_override.save_ledger", save_ledger)
        approve_must_fix_override_ticket("GEN-500", "genhealth", "why")
        assert self._on_disk(worktree).status == "converged"

    def test_a_settled_event_failure_leaves_queue_and_ledger_untouched(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket

        worktree, verdict, _ = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        self._dirty_confirm(worktree, verdict)
        ledger_before = self._ledger_bytes(worktree)
        queue_before = load_dev_queue().model_dump()

        def _record(
            event_type: OrchestratorEventType,
            _payload: dict[str, object],
            *,
            correlation_id: str | None = None,
        ) -> None:
            del correlation_id
            if event_type == OrchestratorEventType.REVIEW_FINDING_SETTLED:
                msg = "event inbox unavailable"
                raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.must_fix_override.record_event", _record)
        with pytest.raises(OSError, match="event inbox unavailable"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert load_dev_queue().model_dump() == queue_before
        assert self._ledger_bytes(worktree) == ledger_before

    def test_override_of_a_running_row_never_reads_the_ledger(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The parked-row precondition is the only guard against a live ledger
        writer: ``dev_queue_lock`` does not cover the ledger file."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        worktree, verdict, events = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch, status=QueueItemStatus.RUNNING
        )
        self._dirty_confirm(worktree, verdict)
        ledger_before = self._ledger_bytes(worktree)
        reads: list[object] = []
        monkeypatch.setattr("cw.dev_queue.must_fix_override.load_ledger", reads.append)

        with pytest.raises(ApproveGateError, match="expected BLOCKED_ON_USER"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "why")

        assert reads == []
        assert events == []
        assert self._ledger_bytes(worktree) == ledger_before

    def test_row_started_running_after_ledger_write_fails_with_rerun(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Shared race protocol (#2834): a worker that starts after the ledger
        write is reported, the write stays on disk, and a rerun is idempotent."""
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.dev_queue import must_fix_override as mfo

        worktree, verdict, _ = self._seed_confirm_park(
            tmp_config_dir, tmp_path, monkeypatch
        )
        self._dirty_confirm(worktree, verdict)
        monkeypatch.setattr(mfo, "row_started_running", lambda *_args: True)

        with pytest.raises(CwError, match="may have been lost"):
            approve_must_fix_override_ticket("GEN-500", "genhealth", "accepted risk")

        ledger = self._on_disk(worktree)
        assert ledger.status == "converged"
        assert len(ledger.confirm_overrides) == 1
        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert task.must_fix_override is not None

        monkeypatch.setattr(mfo, "row_started_running", lambda *_args: False)
        result = approve_must_fix_override_ticket("GEN-500", "genhealth", "rerun")
        assert (
            "ledger_overridden_round" not in result or result["ledger_overridden_round"]
        )
        assert len(self._on_disk(worktree).confirm_overrides) == 1


# ---------------------------------------------------------------------------
# TestApproveTicketLockedResolved — _approve_ticket_locked(resolved_task=...)
# ---------------------------------------------------------------------------


class TestApproveTicketLockedResolved:
    """RFC 0009 / #1083: the gate-recipe path threads the validated row's
    identity through _approve_ticket_locked so the mutation acts on THAT row,
    never a re-resolved duplicate."""

    def test_resolved_task_acts_on_that_row_despite_newer_awaiting_duplicate(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """resolved_task pins the mutation to the caller-validated
        BLOCKED_ON_USER row A even when a strictly-newer
        AWAITING_OPERATOR_SIGNOFF duplicate B exists (which _find_ticket would
        otherwise select via _APPROVABLE_STATUSES newest-wins)."""
        from cw.config import save_state
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        row_a = _make_blocked_task(stage=Stage.PLAN, session_id="sess0001")
        row_a.created_at = datetime(2026, 7, 1, tzinfo=UTC)
        row_b = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess0002",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        row_b.created_at = datetime(2026, 7, 8, tzinfo=UTC)
        save_dev_queue(DevQueueStore(tasks=[row_a, row_b]))
        session = _make_session(
            session_id="sess0001",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth", resolved_task=row_a)

        assert result["from_stage"] == "plan"
        assert result["to_stage"] == "impl"
        store = load_dev_queue()
        # Key on created_at (stable identity): row A's session_id is cleared to
        # None on advance, so it can't identify both rows post-approve.
        by_created = {t.created_at: t for t in store.tasks}
        row_a = by_created[datetime(2026, 7, 1, tzinfo=UTC)]
        row_b = by_created[datetime(2026, 7, 8, tzinfo=UTC)]
        assert row_a.stage == Stage.IMPL
        assert row_a.status == QueueItemStatus.PENDING
        # Row B's signoff gate untouched.
        assert row_b.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert row_b.stage == Stage.REVIEW

    def test_resolved_task_status_mismatch_raises_approve_gate_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Belt-and-suspenders: if the row matched by stable identity no longer
        holds the status the caller validated (e.g. same (ticket_id, client,
        created_at) but the live row is AWAITING while the caller validated
        BLOCKED_ON_USER), fail closed rather than clear a gate never checked."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.exceptions import ApproveGateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        ts = datetime(2026, 7, 3, tzinfo=UTC)
        live = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        live.created_at = ts
        save_dev_queue(DevQueueStore(tasks=[live]))
        # Detached spec with matching identity but the OTHER (validated) status.
        detached = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-x")
        detached.created_at = ts

        with dev_queue_lock(), pytest.raises(ApproveGateError):
            _approve_ticket_locked("GEN-500", "genhealth", resolved_task=detached)

        # The signoff row was NOT cleared.
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert store.tasks[0].stage == Stage.REVIEW

    def test_resolved_task_row_vanished_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """If the resolved row's stable identity is absent from the freshly
        loaded store (e.g. a concurrent delete), fail closed."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.exceptions import ApproveGateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        save_dev_queue(DevQueueStore(tasks=[]))
        gone = _make_blocked_task(stage=Stage.PLAN, session_id="sess-gone")
        gone.created_at = datetime(2026, 7, 4, tzinfo=UTC)

        with dev_queue_lock(), pytest.raises(ApproveGateError):
            _approve_ticket_locked("GEN-500", "genhealth", resolved_task=gone)


# ---------------------------------------------------------------------------
# TestApproveScopeHintGateRelease — #1640: approve must release a
# scope_hint-gated park (disposition="approval_gate"), not just the
# plan_pending_approval/review_pending_approval last_result statuses.
# ---------------------------------------------------------------------------


class TestApproveScopeHintGateRelease:
    """Adjacent to TestApproveTicket (#1640 regression coverage)."""

    @pytest.fixture(autouse=True)
    def _operator_machine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enter_operator_machine(monkeypatch, tmp_path)

    def test_approve_scope_hint_gated_park_releases_via_disposition(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A task parked BLOCKED_ON_USER by _park_scope_hint_gate (disposition
        'approval_gate', last_result.status 'stage_complete') must release on
        approve, not raise (#1630 regression)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-1630",
            disposition="approval_gate",
            scope_hint="large",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-1630",
            last_result={"status": "stage_complete"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.status == QueueItemStatus.PENDING

    def test_approve_scope_hint_gated_park_matches_review_pending_approval(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Parity: the disposition='approval_gate' release path produces the
        same result shape and (stage, status) as the existing
        review_pending_approval release path."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)

        task_a = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-parity-a")
        save_dev_queue(DevQueueStore(tasks=[task_a]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-parity-a",
                        last_result={"status": "review_pending_approval"},
                    )
                ]
            )
        )
        result_a = approve_ticket("GEN-500", "genhealth")
        store_a = load_dev_queue()
        t_a = next(t for t in store_a.tasks if t.ticket_id == "GEN-500")

        task_b = _make_blocked_task(
            ticket_id="GEN-501",
            stage=Stage.REVIEW,
            session_id="sess-parity-b",
            disposition="approval_gate",
            scope_hint="large",
        )
        save_dev_queue(DevQueueStore(tasks=[task_b]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-parity-b",
                        last_result={"status": "stage_complete"},
                    )
                ]
            )
        )
        result_b = approve_ticket("GEN-501", "genhealth")
        store_b = load_dev_queue()
        t_b = next(t for t in store_b.tasks if t.ticket_id == "GEN-501")

        assert result_a.keys() == result_b.keys()
        assert result_a["from_stage"] == result_b["from_stage"]
        assert result_a["to_stage"] == result_b["to_stage"]
        assert result_a["awaiting_signoff"] == result_b["awaiting_signoff"]
        assert result_a["plan_requeued"] == result_b["plan_requeued"]
        assert result_a["finalize_held"] == result_b["finalize_held"]
        assert (t_a.stage, t_a.status) == (t_b.stage, t_b.status)

    def test_approve_error_message_no_longer_suggests_requeue(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A genuinely-not-at-gate task raises without the generic
        "Use 'requeue'" boilerplate, which belongs to the missing-session
        message but not to this disposition/last_result gate. #2692: it now
        names the row's legal next command instead (a same-stage requeue)."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-no-gate")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-no-gate",
            last_result={"status": "ambiguities_pending_resolution"},
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError) as excinfo:
            approve_ticket("GEN-500", "genhealth")

        msg = str(excinfo.value)
        assert "Use 'requeue'" not in msg
        assert "not at an approval gate" in msg
        assert "disposition=None" in msg
        assert msg.endswith(
            " This row is blocked_on_user at stage plan. Run:"
            " `cw dev-queue requeue GEN-500 -c genhealth` (re-run the plan stage)."
        )

    def test_approve_genuinely_not_at_gate_still_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Confirms the fix is scoped: a task with no gating disposition, and
        a task with disposition unset at the wrong stage, both still raise
        and leave the dev-queue row unchanged."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW, session_id="sess-not-gated", disposition=None
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-not-gated",
            last_result={"status": "ambiguities_pending_resolution"},
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(ApproveGateError):
            approve_ticket("GEN-500", "genhealth")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.REVIEW

        # Second sub-case: disposition not 'approval_gate', wrong stage (PLAN).
        task2 = _make_blocked_task(
            ticket_id="GEN-502",
            stage=Stage.PLAN,
            session_id="sess-not-gated-2",
            disposition=None,
        )
        save_dev_queue(DevQueueStore(tasks=[task2]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-not-gated-2",
                        last_result={"status": "blocked"},
                    )
                ]
            )
        )

        with pytest.raises(ApproveGateError):
            approve_ticket("GEN-502", "genhealth")

    def test_approve_scope_hint_gated_park_releases_with_null_last_result(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """disposition='approval_gate' releases the task even when
        session.last_result is None -- the disposition check is independent
        of (and does not require) a populated last_result. Confirms
        `_not_at_approval_gate` short-circuits on the disposition clause
        alone."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-1630-null-result",
            disposition="approval_gate",
            scope_hint="large",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(session_id="sess-1630-null-result", last_result=None)
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.status == QueueItemStatus.PENDING

    def test_approve_signoff_two_step_unaffected_by_scope_hint_disposition(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The #1630 scope_hint-gated shape (disposition='approval_gate',
        scope_hint='large', last_result.status='stage_complete') combined
        with a ticket-level signoff requirement still needs two approves:
        the first parks for signoff (clearing the 'approval_gate'
        disposition to 'signoff_gate'), the second releases to FINALIZE."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-1630-signoff",
            disposition="approval_gate",
            scope_hint="large",
        )
        task.signoff = "operator"
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-1630-signoff",
            last_result={"status": "stage_complete"},
        )
        save_state(CwState(sessions=[session]))

        first = approve_ticket("GEN-500", "genhealth")

        assert first["awaiting_signoff"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert t.disposition == "signoff_gate"
        assert t.stage == Stage.REVIEW

        second = approve_ticket("GEN-500", "genhealth")

        assert second["awaiting_signoff"] is False
        assert second["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.FINALIZE

    def test_cli_approve_releases_scope_hint_gated_park(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """CLI-level: `cw dev-queue approve` releases a scope_hint-gated park
        (#1630 shape) with exit_code 0."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-1630-cli",
            disposition="approval_gate",
            scope_hint="large",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-1630-cli",
            last_result={"status": "stage_complete"},
        )
        save_state(CwState(sessions=[session]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "approve", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code == 0, result.output
        assert "review -> finalize" in result.output


# ---------------------------------------------------------------------------
# TestApproveTicketLockedForceHold — operator_initiated caller-provenance gate
# ---------------------------------------------------------------------------


class TestApproveTicketLockedForceHold:
    """RFC 0011 A3 (#1160): the A3 force hold is skipped for a human
    ``cw dev-queue approve`` (``operator_initiated=True``) and fires for every
    automatic caller, which omits the kwarg and gets the fail-safe default."""

    def _arm_force_held_review_row(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        session_id: str,
        scope_hint: str | None = None,
    ) -> TicketTask:
        """Save a BLOCKED_ON_USER REVIEW row with the force hold armed, plus its
        owning session carrying a review_pending_approval last_result."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW, session_id=session_id, scope_hint=scope_hint
        )
        task.hold_finalize = "manual"
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id=session_id,
                        last_result={"status": "review_pending_approval"},
                    )
                ]
            )
        )
        return task

    def test_approve_locked_force_held_review_ticket_default_kwarg_holds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Omitting operator_initiated treats the call as automatic: the row
        stays exactly as parked and finalize_held comes back True."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        self._arm_force_held_review_row(tmp_config_dir, tmp_path, "sess-fh-1")

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth")

        assert result["finalize_held"] is True
        assert result["awaiting_signoff"] is False
        assert result["from_stage"] == "review"
        assert result["to_stage"] == "review"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.REVIEW
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_approve_locked_operator_initiated_true_bypasses_force_hold(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """operator_initiated=True is the human release: the force-hold check is
        skipped entirely and the ticket advances."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        self._arm_force_held_review_row(tmp_config_dir, tmp_path, "sess-fh-2")

        with dev_queue_lock():
            result = _approve_ticket_locked(
                "GEN-500", "genhealth", operator_initiated=True
            )

        assert result["finalize_held"] is False
        assert result["awaiting_signoff"] is False
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.status == QueueItemStatus.PENDING

    def test_approve_locked_auto_reactor_style_call_stays_held(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The gate-recipe reactor's exact call shape (resolved_task pinned, no
        operator_initiated) holds rather than approving."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        task = self._arm_force_held_review_row(tmp_config_dir, tmp_path, "sess-fh-3")

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth", resolved_task=task)

        assert result["finalize_held"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.REVIEW
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_approve_locked_finalize_held_key_always_present_on_other_paths(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """finalize_held is part of the return contract on every path, not only
        the force-hold one: an unreviewed-plan requeue and an ordinary advance
        both report False."""
        from cw.config import save_state
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(spec=False, soundness=False),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-fh-4")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-fh-4",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        with dev_queue_lock():
            requeued = _approve_ticket_locked("GEN-500", "genhealth")
        assert requeued["plan_requeued"] is True
        assert requeued["finalize_held"] is False

        # Now the reviewed-plan advance path.
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        advanced_task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-fh-5")
        save_dev_queue(DevQueueStore(tasks=[advanced_task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-fh-5",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )
        with dev_queue_lock():
            advanced = _approve_ticket_locked("GEN-500", "genhealth")
        assert advanced["to_stage"] == "impl"
        assert advanced["finalize_held"] is False

    def test_clear_signoff_gate_path_unaffected_by_force_hold(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """An already-signoff-parked row with the force hold armed still clears
        via _clear_signoff_gate on the human approve path, exactly as today."""
        from cw.dev_queue import approve_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        task.hold_finalize = "manual"
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["awaiting_signoff"] is False
        assert result["finalize_held"] is False
        assert result["from_stage"] == "review"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.FINALIZE

    def test_both_gates_armed_manual_approve_hits_signoff_not_force_hold(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Human approve with both gates armed: the force-hold branch is skipped
        (operator_initiated=True) and the unchanged signoff elif parks the row."""
        from cw.dev_queue import approve_ticket

        task = self._arm_force_held_review_row(tmp_config_dir, tmp_path, "sess-fh-6")
        task.signoff = "operator"
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["finalize_held"] is False
        assert result["awaiting_signoff"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert t.disposition == "signoff_gate"
        assert t.stage == Stage.REVIEW

    def test_approve_locked_operator_initiated_bypasses_hold_with_scope_hint(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """D4 (#1617): a scope_hint == 'large' task still advances via the human
        release path -- _approve_ticket_locked is a gate-release site, excluded
        from the new scope_hint gate (item 1), so it must not regress the
        force-hold bypass this class otherwise verifies."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        self._arm_force_held_review_row(
            tmp_config_dir, tmp_path, "sess-fh-scope-1", scope_hint="large"
        )

        with dev_queue_lock():
            result = _approve_ticket_locked(
                "GEN-500", "genhealth", operator_initiated=True
            )

        assert result["finalize_held"] is False
        assert result["awaiting_signoff"] is False
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.status == QueueItemStatus.PENDING

    def test_approve_locked_emits_scope_routing_decision_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """_approve_ticket_locked logs the #1617 scope-routing audit event on
        the gate-release path too (D4) -- rule='gate_release', and the
        disposition field reflects which branch actually fired, distinct from
        task.disposition (this branch performs no mutation of its own when the
        force hold is bypassed by operator_initiated=True)."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.models import OrchestratorEventType

        events = capture_events(
            "cw.dev_queue.approval_audit", OrchestratorEventType.SCOPE_ROUTING_DECISION
        )
        self._arm_force_held_review_row(
            tmp_config_dir, tmp_path, "sess-fh-scope-2", scope_hint="large"
        )

        with dev_queue_lock():
            _approve_ticket_locked("GEN-500", "genhealth", operator_initiated=True)

        assert len(events) == 1
        _etype, payload, correlation_id = events[0]
        assert payload["ticket_id"] == "GEN-500"
        assert payload["client"] == "genhealth"
        assert payload["scope_hint"] == "large"
        assert payload["sentinel_tier"] is None
        assert payload["resolved_tier"] == "large"
        assert payload["rule"] == "gate_release"
        assert payload["disposition"] == "advanced"
        # #2767 (R13d): the release stamped an operator review approval; the
        # fixture sentinel carries no review.reviewed_sha, so the head is None.
        assert payload["approver_kind"] == "operator"
        assert payload["reviewed_sha"] is None
        assert payload["review_approval_before"] == {
            "approved_at": None,
            "approver_kind": None,
            "reviewed_sha": None,
        }
        assert payload["review_approval_after"]["approver_kind"] == "operator"
        assert payload["review_approval_after"]["reviewed_sha"] is None
        assert correlation_id == "GEN-500"

    def test_approve_locked_finalize_hold_branch_event_carries_null_stamp(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#2767 (R13d): the held path stamps nothing, so the
        ``finalize_hold_branch`` event carries both new keys as None."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock
        from cw.models import OrchestratorEventType

        events = capture_events(
            "cw.dev_queue.approval_audit", OrchestratorEventType.SCOPE_ROUTING_DECISION
        )
        self._arm_force_held_review_row(tmp_config_dir, tmp_path, "sess-fh-ev-1")

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth")

        assert result["finalize_held"] is True
        assert result["review_approver_kind"] is None
        assert result["review_approved_sha"] is None
        assert len(events) == 1
        _etype, payload, _cid = events[0]
        assert payload["disposition"] == "finalize_hold_branch"
        assert "approver_kind" in payload
        assert payload["approver_kind"] is None
        assert "reviewed_sha" in payload
        assert payload["reviewed_sha"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.review_approved_at is None
        assert t.review_approver_kind is None
        assert t.review_approved_sha is None

    def test_approve_locked_operator_bypasses_force_hold_after_stage_complete(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Per-ticket hold_finalize='manual' parked by a plain stage_complete
        completion (last_result.status='stage_complete', disposition=
        finalize_gate_held) -- not review_pending_approval -- still releases
        via operator-initiated approve (#2410's primary repro). hold_finalize
        is left untouched: it is a standing per-ticket policy, not a one-shot
        latch (see docs/headless-contract.md's "Releasing the hold")."""
        from cw.config import save_state
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION, approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-fh-sc-1",
            disposition=FINALIZE_GATE_HELD_DISPOSITION,
        )
        task.hold_finalize = "manual"
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-fh-sc-1",
                        last_result={"status": "stage_complete"},
                    )
                ]
            )
        )

        result = approve_ticket("GEN-500", "genhealth")

        assert result["finalize_held"] is False
        assert result["awaiting_signoff"] is False
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.status == QueueItemStatus.PENDING
        assert t.hold_finalize == "manual"

    def test_approve_locked_releases_lane_finalize_gate_after_stage_complete(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Lane-level finalize_gate='manual' (no per-ticket hold_finalize),
        parked by the real routing path (apply_staged_decision) via a plain
        stage_complete, also releases via operator-initiated approve (#2410,
        mattGenhealth's comment). There is no per-row flag to clear here, so
        hold_finalize stays None."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.dispatch import apply_staged_decision
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            status=QueueItemStatus.RUNNING,
            session_id="sess-fh-lane-1",
        )
        assert task.hold_finalize is None
        clients = {
            "genhealth": ClientConfig(
                name="genhealth",
                workspace_path=tmp_path,
                lanes=[LaneConfig(name=DEFAULT_LANE, finalize_gate="manual")],
            )
        }
        apply_staged_decision(task, "stage_complete", None, clients)

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "finalize_gate_held"
        assert task.hold_finalize is None

        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-fh-lane-1",
                        last_result={"status": "stage_complete"},
                    )
                ]
            )
        )

        result = approve_ticket("GEN-500", "genhealth")

        assert result["finalize_held"] is False
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.status == QueueItemStatus.PENDING
        assert t.hold_finalize is None

    def test_approve_locked_automatic_caller_stays_held_after_stage_complete(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Regression guard (#2410): the widened disposition check only
        widens what an operator-initiated call may do. An automatic caller
        (resolved_task pinned, no operator_initiated) still holds after a
        plain stage_complete park with disposition=finalize_gate_held -- the
        actual protection is the pre-existing `not operator_initiated and
        _should_force_hold_finalize(...)` guard inside
        _approve_ticket_locked's branch chain, unaffected by the
        disposition-tuple widening in _not_at_approval_gate."""
        from cw.config import load_state, save_state
        from cw.dev_queue import (
            FINALIZE_GATE_HELD_DISPOSITION,
            _approve_ticket_locked,
            dev_queue_lock,
        )

        task = self._arm_force_held_review_row(tmp_config_dir, tmp_path, "sess-fh-7")
        task.disposition = FINALIZE_GATE_HELD_DISPOSITION
        save_dev_queue(DevQueueStore(tasks=[task]))
        state = load_state()
        session = state.find_by_name_or_id("sess-fh-7")
        assert session is not None
        session.last_result = {"status": "stage_complete"}
        save_state(state)

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth", resolved_task=task)

        assert result["finalize_held"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.REVIEW
        assert t.status == QueueItemStatus.BLOCKED_ON_USER


# ---------------------------------------------------------------------------
# TestReviewApprovalRecord — the v48 review-approval stamp (#2767)
# ---------------------------------------------------------------------------

_HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"
# The finalize Step 4.0 park sentinel shape (#2767): no review.reviewed_sha.
_STEP40_PARK_RESULT: dict[str, object] = {
    "status": "review_pending_approval",
    "stage_reached": "stage4a_merge_gate",
    "scope": {"tier": "large"},
}


def _review_gate_result(reviewed_sha: str | None = _HEAD_SHA) -> dict[str, object]:
    review: dict[str, object] = {"agents_run": 3}
    if reviewed_sha is not None:
        review["reviewed_sha"] = reviewed_sha
    return {"status": "review_pending_approval", "review": review}


def _seed_gate_row(
    tmp_config_dir: Path,
    tmp_path: Path,
    *,
    stage: Stage = Stage.REVIEW,
    last_result: dict[str, object] | None = None,
    signoff: bool = False,
) -> TicketTask:
    """Persist one BLOCKED_ON_USER row bound to a session parked at a gate."""
    from cw.config import save_state
    from cw.models import CwState

    _write_client_yaml(tmp_config_dir, tmp_path)
    task = _make_blocked_task(stage=stage, session_id="sess-rv-48")
    if signoff:
        task.signoff = "operator"
    save_dev_queue(DevQueueStore(tasks=[task]))
    result = last_result if last_result is not None else _review_gate_result()
    save_state(
        CwState(sessions=[_make_session(session_id="sess-rv-48", last_result=result)])
    )
    return task


def _only_row() -> TicketTask:
    return next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")


class TestStageStopRelease:
    """#4420: ``approve`` releases one operator stop, and only a person can."""

    @staticmethod
    def _seed(
        tmp_config_dir: Path,
        tmp_path: Path,
        *,
        stage: Stage = Stage.PLAN,
        held: bool = True,
        status: str = "stage_complete",
        gates: tuple[str, ...] = ("impl_gate", "review_gate"),
        **row: object,
    ) -> None:
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(
            tmp_config_dir, tmp_path, extra=dict.fromkeys(gates, "manual")
        )
        task = _make_blocked_task(
            stage=stage,
            session_id="sess-stop",
            disposition=STAGE_STOP_HELD_DISPOSITION if held else status,
        )
        save_dev_queue(DevQueueStore(tasks=[task.model_copy(update=row)]))
        session = _make_session(session_id="sess-stop", last_result={"status": status})
        save_state(CwState(sessions=[session]))

    @pytest.fixture(autouse=True)
    def _no_reviewed_plan(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No plan carries review markers unless a test says so."""
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )

    def test_one_approve_releases_one_stop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket
        from cw.dispatch import apply_staged_decision

        self._seed(tmp_config_dir, tmp_path)

        result = approve_ticket("GEN-500", "genhealth")

        assert (result["from_stage"], result["to_stage"]) == ("plan", "impl")
        assert "stage_stop_held" not in result
        row = _only_row()
        assert (row.stage, row.status) == (Stage.IMPL, QueueItemStatus.PENDING)
        # The next boundary has its own stop.
        row.status = QueueItemStatus.RUNNING
        apply_staged_decision(
            row,
            "stage_complete",
            {"status": "stage_complete", "stage_reached": "stage2_impl"},
            {"genhealth": get_client("genhealth")},
        )
        assert row.stage is Stage.IMPL
        assert row.disposition == STAGE_STOP_HELD_DISPOSITION

    def test_the_review_stop_is_released_too(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket

        self._seed(tmp_config_dir, tmp_path, stage=Stage.IMPL)
        assert approve_ticket("GEN-500", "genhealth")["to_stage"] == "review"
        assert _only_row().stage is Stage.REVIEW

    def test_a_held_plan_without_review_markers_advances(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The seam only holds results dispatch would have advanced, so sending
        this row back for plan review would park it here again forever."""
        from cw.dev_queue import approve_ticket

        self._seed(tmp_config_dir, tmp_path, gates=("impl_gate",))
        result = approve_ticket("GEN-500", "genhealth")
        assert result["plan_requeued"] is False
        assert _only_row().stage is Stage.IMPL

    @pytest.mark.parametrize("gates", [("impl_gate",), ()], ids=["stop", "omitted"])
    def test_an_unreviewed_plan_gate_still_goes_back_to_plan_review(
        self, tmp_config_dir: Path, tmp_path: Path, gates: tuple[str, ...]
    ) -> None:
        from cw.dev_queue import approve_ticket

        self._seed(
            tmp_config_dir,
            tmp_path,
            held=False,
            status="plan_pending_approval",
            gates=gates,
        )
        result = approve_ticket("GEN-500", "genhealth")
        assert result["plan_requeued"] is True
        assert _only_row().stage is Stage.PLAN
        assert _only_row().status is QueueItemStatus.PENDING

    def test_a_pending_ledger_still_goes_back_to_plan(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket
        from tests._shared.plan_ledger_builders import make_ledger_finding, seed_ledger

        digest = seed_ledger(
            make_ledger_finding(
                original_severity="MUST_FIX", effective_severity="MUST_FIX"
            ),
            ticket_id="GEN-500",
            client="genhealth",
        )
        self._seed(tmp_config_dir, tmp_path, plan_ledger_digest=digest)
        result = approve_ticket("GEN-500", "genhealth")
        assert result["plan_ledger_pending"] is True
        assert result["plan_requeued"] is True
        assert _only_row().stage is Stage.PLAN

    def test_an_automatic_approve_changes_nothing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        self._seed(tmp_config_dir, tmp_path, held=False, status="plan_pending_approval")
        before = load_dev_queue()
        audit = capture_events("cw.dev_queue.approval_audit")

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth", plan_reviewed=True)

        assert result == {
            "from_stage": "plan",
            "to_stage": "plan",
            "ticket_id": "GEN-500",
            "client": "genhealth",
            "awaiting_signoff": False,
            "plan_requeued": False,
            "finalize_held": False,
            "plan_approved_fingerprint": None,
            "plan_promoted": False,
            "body_drift_warning": None,
            "review_approver_kind": None,
            "review_approved_sha": None,
            "stage_stop_held": True,
        }
        assert load_dev_queue() == before
        assert audit == []

    def test_a_plain_requeue_reruns_the_same_stage(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        self._seed(tmp_config_dir, tmp_path)
        requeue_ticket("GEN-500", "genhealth")
        assert _only_row().stage is Stage.PLAN
        assert _only_row().status is QueueItemStatus.PENDING

    def test_an_operator_requeue_to_the_stage_releases(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        self._seed(tmp_config_dir, tmp_path, stage=Stage.IMPL)
        requeue_ticket(
            "GEN-500", "genhealth", stage_override="review", operator_release=True
        )
        assert _only_row().stage is Stage.REVIEW

    def test_the_refusal_names_the_disposition(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket

        self._seed(tmp_config_dir, tmp_path, held=False, status="blocked")
        with pytest.raises(ApproveGateError, match="'stage_stop_held'"):
            approve_ticket("GEN-500", "genhealth")


class TestReviewApprovalRecord:
    """#2767: a REVIEW-stage release records who approved which reviewed head."""

    def test_direct_advance_stamps_operator_and_reviewed_sha(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket

        _seed_gate_row(tmp_config_dir, tmp_path)

        result = approve_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "finalize"
        assert result["review_approver_kind"] == "operator"
        assert result["review_approved_sha"] == _HEAD_SHA
        t = _only_row()
        assert t.stage == Stage.FINALIZE
        assert t.review_approver_kind == "operator"
        assert t.review_approved_sha == _HEAD_SHA
        assert t.review_approved_at is not None

    def test_audit_failure_keeps_the_persisted_approval(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed audit event never undoes the approval the row records."""
        from cw.dev_queue import approve_ticket
        from cw.models import OrchestratorEventType

        _seed_gate_row(tmp_config_dir, tmp_path)

        def _raise_event(
            event_type: OrchestratorEventType,
            *_args: object,
            **_kwargs: object,
        ) -> None:
            message = "event inbox unavailable"
            if event_type == OrchestratorEventType.SCOPE_ROUTING_DECISION:
                raise OSError(message)

        monkeypatch.setattr("cw.dev_queue.approval_audit.record_event", _raise_event)

        with caplog.at_level(logging.WARNING, logger="cw.dev_queue.approval_audit"):
            result = approve_ticket("GEN-500", "genhealth")

        assert result["audit_event_recorded"] is False
        assert result["review_approver_kind"] == "operator"
        assert result["review_approved_sha"] == _HEAD_SHA
        t = _only_row()
        assert t.stage == Stage.FINALIZE
        assert t.review_approver_kind == "operator"
        assert t.review_approved_sha == _HEAD_SHA
        assert any(
            r.levelno == logging.WARNING and "audit event failed" in r.getMessage()
            for r in caplog.records
        )

    def test_audit_success_reports_event_recorded(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket

        _seed_gate_row(tmp_config_dir, tmp_path)

        assert approve_ticket("GEN-500", "genhealth")["audit_event_recorded"] is True

    def test_sentinel_without_reviewed_sha_stamps_none_sha(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Recorded absence: the kind is stamped, the head is None."""
        from cw.dev_queue import approve_ticket

        _seed_gate_row(tmp_config_dir, tmp_path, last_result=_review_gate_result(None))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["review_approver_kind"] == "operator"
        assert result["review_approved_sha"] is None
        t = _only_row()
        assert t.review_approver_kind == "operator"
        assert t.review_approved_sha is None
        assert t.review_approved_at is not None

    def test_automatic_caller_stamps_recipe(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The gate-recipe shape (no operator_initiated) records ``recipe``,
        and its scope-routing event carries the same kind and head."""
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        events = capture_events(
            "cw.dev_queue.approval_audit", OrchestratorEventType.SCOPE_ROUTING_DECISION
        )
        _seed_gate_row(tmp_config_dir, tmp_path)

        with dev_queue_lock():
            result = _approve_ticket_locked("GEN-500", "genhealth")

        assert result["review_approver_kind"] == "recipe"
        assert result["review_approved_sha"] == _HEAD_SHA
        assert _only_row().review_approver_kind == "recipe"
        _etype, payload, _cid = events[0]
        assert payload["disposition"] == "advanced"
        assert payload["approver_kind"] == "recipe"
        assert payload["reviewed_sha"] == _HEAD_SHA

    def test_signoff_reroute_stamps_and_signoff_clear_keeps_record(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The first approve re-routes to signoff and stamps; the second
        (signoff clear) stamps nothing, reports None/None and keeps the record."""
        from cw.dev_queue import approve_ticket

        events = capture_events(
            "cw.dev_queue.approval_audit", OrchestratorEventType.SCOPE_ROUTING_DECISION
        )
        _seed_gate_row(tmp_config_dir, tmp_path, signoff=True)

        first = approve_ticket("GEN-500", "genhealth")

        assert first["awaiting_signoff"] is True
        assert first["review_approver_kind"] == "operator"
        assert first["review_approved_sha"] == _HEAD_SHA
        parked = _only_row()
        assert parked.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        stamped_at = parked.review_approved_at
        assert stamped_at is not None
        assert parked.review_approved_sha == _HEAD_SHA
        _etype, payload, _cid = events[0]
        assert payload["disposition"] == "signoff_branch"
        assert payload["approver_kind"] == parked.review_approver_kind
        assert payload["reviewed_sha"] == parked.review_approved_sha

        second = approve_ticket("GEN-500", "genhealth")

        assert second["to_stage"] == "finalize"
        assert second["review_approver_kind"] is None
        assert second["review_approved_sha"] is None
        cleared = _only_row()
        assert cleared.stage == Stage.FINALIZE
        assert cleared.review_approved_at == stamped_at
        assert cleared.review_approver_kind == "operator"
        assert cleared.review_approved_sha == _HEAD_SHA

    def test_plan_approves_stamp_nothing_and_emit_null_keys(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A plan_requeued approve and a plain PLAN advance record no review
        approval and carry both audit keys as None."""
        from cw.dev_queue import approve_ticket

        events = capture_events(
            "cw.dev_queue.approval_audit", OrchestratorEventType.SCOPE_ROUTING_DECISION
        )
        target = "cw.dev_queue.lifecycle.fetch_approved_plan_comment"
        plan_result: dict[str, object] = {"status": "plan_pending_approval"}
        for reviewed, disposition in ((False, "plan_requeued"), (True, "advanced")):
            stub_fetch_plan(
                monkeypatch, plan_body(spec=reviewed, soundness=reviewed), target=target
            )
            events.clear()
            _seed_gate_row(
                tmp_config_dir, tmp_path, stage=Stage.PLAN, last_result=plan_result
            )

            result = approve_ticket("GEN-500", "genhealth")

            assert result["plan_requeued"] is not reviewed
            assert result["review_approver_kind"] is None
            assert result["review_approved_sha"] is None
            _assert_no_review_record(_only_row())
            _etype, payload, _cid = events[0]
            assert payload["disposition"] == disposition
            assert "approver_kind" in payload
            assert payload["approver_kind"] is None
            assert "reviewed_sha" in payload
            assert payload["reviewed_sha"] is None

    def test_event_survives_a_regress_that_clears_the_row(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """R13d: after ``_stage_regress`` clears the row fields, the persisted
        ``dispatch.scope_routing_decision`` event still names the approver
        kind and the reviewed head."""
        from cw.dev_queue import approve_ticket
        from cw.events import read_events

        _seed_gate_row(tmp_config_dir, tmp_path)
        approve_ticket("GEN-500", "genhealth")
        store = load_dev_queue()
        _stage_regress(store.tasks[0], Stage.REVIEW)
        save_dev_queue(store)

        _assert_no_review_record(_only_row())
        audit = read_events(event_types=[OrchestratorEventType.SCOPE_ROUTING_DECISION])
        assert len(audit) == 1
        assert audit[0].payload["approver_kind"] == "operator"
        assert audit[0].payload["reviewed_sha"] == _HEAD_SHA

    @pytest.mark.parametrize("operator_initiated", [True, False])
    def test_step40_park_stays_refused_at_terminal_stage(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        operator_initiated: bool,
    ) -> None:
        """R18: a FINALIZE row bound to the Step 4.0 park sentinel is refused by
        the unchanged terminal-stage guard for every caller; the row is
        untouched and no audit event is emitted."""
        from cw.dev_queue import _approve_ticket_locked, approve_ticket, dev_queue_lock
        from cw.exceptions import ApproveGateError

        events = capture_events("cw.dev_queue.approval")
        audit_events = capture_events("cw.dev_queue.approval_audit")
        _seed_gate_row(
            tmp_config_dir,
            tmp_path,
            stage=Stage.FINALIZE,
            last_result=dict(_STEP40_PARK_RESULT),
        )

        with pytest.raises(ApproveGateError, match="terminal stage"):
            approve_ticket("GEN-500", "genhealth")
        with dev_queue_lock(), pytest.raises(ApproveGateError, match="terminal stage"):
            _approve_ticket_locked(
                "GEN-500", "genhealth", operator_initiated=operator_initiated
            )

        t = _only_row()
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.FINALIZE
        _assert_no_review_record(t)
        assert events == []
        assert audit_events == []


# ---------------------------------------------------------------------------
# TestRequeueTicket — requeue_ticket() mutation function
# ---------------------------------------------------------------------------


class TestRequeueTicket:
    """Tests for requeue_ticket()."""

    def test_requeue_at_current_stage(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """BLOCKED_ON_USER → PENDING at same stage (no --stage)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess9001")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "plan"
        assert result["to_stage"] == "plan"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.PLAN
        assert t.session_id is None

    def test_requeue_with_forward_stage_override(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--stage that is forward in pipeline moves task forward."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        # No worktree exists in this test, so the #1681 impl-bypass guard
        # falls through to the tracker check -- stub it deterministically
        # rather than let it hit a real (unstubbed) `gh` call.
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess9002")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        assert result["from_stage"] == "plan"
        assert result["to_stage"] == "impl"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_forward_to_review_sets_high_water_to_review(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A forward requeue (plan -> review) raises stage_high_water to the
        target stage (GitHub #1361)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-hw1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        requeue_ticket("GEN-500", "genhealth", stage_override="review")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage_high_water == Stage.REVIEW

    def test_requeue_forward_to_finalize_keeps_review_approval(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2767: a forward requeue (review -> finalize) re-runs no review, so
        the recorded review approval survives for Step 4.0 to check."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-fwd-rv")
        _stamp_review_record(task)
        save_dev_queue(DevQueueStore(tasks=[task]))

        requeue_ticket("GEN-500", "genhealth", stage_override="finalize")

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.FINALIZE
        assert t.review_approver_kind == "operator"
        assert t.review_approved_sha == _REVIEWED_SHA
        assert t.review_approved_at is not None

    def test_requeue_forward_override_emits_stage_changed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Forward stage_override (plan→impl) emits task.stage_changed advance."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        # No worktree exists in this test; stub the tracker fallback the
        # #1681 impl-bypass guard falls through to (see test above).
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-fwd1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        assert len(events) == 1
        _, payload, corr = events[0]
        assert corr == "GEN-500"
        assert payload["old_stage"] == Stage.PLAN
        assert payload["new_stage"] == Stage.IMPL
        assert payload["direction"] == "advance"

    def test_requeue_same_stage_override_emits_no_stage_changed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A same-stage requeue stays silent on task.stage_changed (Decision 1).

        stage_override equal to the current stage exercises _apply_requeue_stage's
        forward/same-stage tail; the shared helper's old==new guard must suppress
        the emit. The status move (BLOCKED_ON_USER→PENDING) still emits
        task.transition, so we assert that fired to prove the guard is
        stage-scoped, not a blanket no-op.
        """
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        # One capture for all event types — a second capture_events on the same
        # module would clobber the first's monkeypatch of record_event.
        events = capture_events("cw.dev_queue.lifecycle")
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-same1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        requeue_ticket("GEN-500", "genhealth", stage_override="plan")

        types = [etype for etype, _, _ in events]
        assert OrchestratorEventType.TASK_STAGE_CHANGED not in types
        assert types.count(OrchestratorEventType.TASK_TRANSITION) == 1

    def test_requeue_backward_stage_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Backward --stage raises RequeueStageError."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess9003")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError, match="regress"):
            requeue_ticket("GEN-500", "genhealth", stage_override="plan")

    def test_requeue_stage_not_in_client_pipeline_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """--stage review against a pipeline that excludes review raises.

        This branch (_validate_stage_in_pipeline, extracted from the former
        inline membership check) was previously untested — regression guard
        added alongside the #1682 extraction to lock in the refactor.
        """
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        write_clients_yaml(
            ClientSpec(
                "genhealth",
                tmp_path / "ws",
                extra=pipeline_stages_extra("plan", "impl"),
            ),
            ensure_workspaces=True,
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess9004")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError, match="not in the pipeline"):
            requeue_ticket("GEN-500", "genhealth", stage_override="review")

    def test_requeue_honors_lane_pipeline_stages_override(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A lane's pipeline.stages override, not the client default, governs
        --stage validation (#2216)."""
        from cw.dev_queue import requeue_ticket

        _setup_client_with_pipeline_stages(
            tmp_config_dir,
            tmp_path,
            ["plan", "impl"],
            lane="wide",
            lane_stages=["plan", "impl", "review", "finalize"],
        )
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess9005", lane="wide")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="review")

        assert result["from_stage"] == "impl"
        assert result["to_stage"] == "review"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.REVIEW
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_stage_absent_from_lane_pipeline_raises_naming_lane(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A lane's narrower pipeline.stages override refuses a stage the
        client default would have allowed -- no silent fallback to the
        client default (#2216)."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _setup_client_with_pipeline_stages(
            tmp_config_dir,
            tmp_path,
            ["plan", "impl", "review", "finalize"],
            lane="restricted",
            lane_stages=["plan", "impl"],
        )
        task = _make_blocked_task(
            stage=Stage.IMPL, session_id="sess9006", lane="restricted"
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError, match="lane 'restricted'"):
            requeue_ticket("GEN-500", "genhealth", stage_override="review")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_requeue_current_stage_absent_from_lane_pipeline_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A lane pipeline must contain the current stage before requeue indexing."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _setup_client_with_pipeline_stages(
            tmp_config_dir,
            tmp_path,
            ["plan", "impl", "review", "finalize"],
            lane="restricted",
            lane_stages=["plan", "review"],
        )
        task = _make_blocked_task(
            stage=Stage.IMPL, session_id="sess9007", lane="restricted"
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError, match=r"Stage 'impl'.*lane 'restricted'"):
            requeue_ticket("GEN-500", "genhealth", stage_override="review")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_requeue_non_blocked_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """PENDING task raises RequeueStateError."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="GEN-500",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER"):
            requeue_ticket("GEN-500", "genhealth")

    def test_requeue_running_task_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """RUNNING task raises RequeueStateError."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="GEN-500",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER"):
            requeue_ticket("GEN-500", "genhealth")

    # -- Issue #917: allow_regress backward-regress behavior ----------------

    def test_regress_backward_allowed(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """allow_regress=True + backward stage on BLOCKED task succeeds."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess9101")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="impl", allow_regress=True
        )

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "impl"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL
        assert t.status == QueueItemStatus.PENDING

    def test_regress_without_stage_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """allow_regress=True with no stage_override raises RequeueStageError."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess9102")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(
            RequeueStageError,
            match="--regress requires a backward --stage target on a blocked task",
        ):
            requeue_ticket("GEN-500", "genhealth", allow_regress=True)

    def test_regress_refused_on_running(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """allow_regress + backward stage on a RUNNING task raises."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess9103",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket(
                "GEN-500", "genhealth", stage_override="impl", allow_regress=True
            )

    def test_regress_forward_target_is_inert(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """allow_regress + forward/same stage is not an error (inert flag)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        # No worktree exists in this test; stub the tracker fallback the
        # #1681 impl-bypass guard falls through to.
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess9104")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="impl", allow_regress=True
        )

        assert result["from_stage"] == "plan"
        assert result["to_stage"] == "impl"
        assert result["regressed"] is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL

    def test_regress_return_dict_reports_regressed_and_attempts(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Backward regress reports regressed + attempts; forward reports neither."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        # No worktree exists in this test; stub the tracker fallback the
        # #1681 impl-bypass guard falls through to for the forward GEN-501
        # call below (backward regress calls are unaffected by the guard).
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess9105")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="impl", allow_regress=True
        )
        assert result["regressed"] is True
        assert result["regress_attempts"] == 1

        # Forward requeue (no allow_regress): regressed False, attempts 0.
        task2 = _make_blocked_task(
            ticket_id="GEN-501", stage=Stage.PLAN, session_id="sess9106"
        )
        save_dev_queue(DevQueueStore(tasks=[task2]))
        result2 = requeue_ticket("GEN-501", "genhealth", stage_override="impl")
        assert result2["regressed"] is False
        assert result2["regress_attempts"] == 0

        # Same-stage with allow_regress=True (inert): regressed False, attempts 0.
        task3 = _make_blocked_task(
            ticket_id="GEN-502", stage=Stage.IMPL, session_id="sess9107"
        )
        save_dev_queue(DevQueueStore(tasks=[task3]))
        result3 = requeue_ticket(
            "GEN-502", "genhealth", stage_override="impl", allow_regress=True
        )
        assert result3["regressed"] is False
        assert result3["regress_attempts"] == 0

    # -- AWAITING_OPERATOR_SIGNOFF requeue lever (RFC 0007 Phase 3, #990) ----

    def test_requeue_forward_from_awaiting_signoff_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF ticket can requeue forward without --regress."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-req-1",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="finalize")

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "finalize"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.FINALIZE
        assert t.session_id is None

    def test_requeue_regress_from_awaiting_signoff_to_impl_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """--regress moves an AWAITING_OPERATOR_SIGNOFF ticket backward.

        The reject-a-ship lever: an operator can send a signoff-parked ticket
        back to an earlier stage instead of clearing the gate forward.
        """
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-req-2",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="impl", allow_regress=True
        )

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "impl"
        assert result["regressed"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.IMPL
        assert t.regress_attempts == 1

    @pytest.mark.parametrize("measured", [True, False, None])
    def test_requeue_manual_regress_from_finalize_stamps_merge_conflict_detected(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        measured: bool | None,
    ) -> None:
        """#2421: the manual ``--regress`` path carries no blocker at all, so it
        measures MERGE_HEAD itself and stamps the same flag Rule 5a does."""
        from cw.dev_queue import requeue_ticket
        from cw.dev_queue.requeue import stage_gate as requeue_mod

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_worktree = tmp_path / "wt"
        seen: list[Path | None] = []

        def _probe(path: Path | None) -> bool | None:
            seen.append(path)
            return measured

        monkeypatch.setattr(
            requeue_mod, "resolve_task_worktree", lambda _t, _c: stub_worktree
        )
        monkeypatch.setattr(requeue_mod, "merge_in_progress", _probe)
        task = _make_blocked_task(stage=Stage.FINALIZE, session_id="sess-mcd-1")
        task.stage_base_ref = "sha-original"
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="impl", allow_regress=True
        )

        assert result["regressed"] is True
        assert seen == [stub_worktree]
        t = load_dev_queue().tasks[0]
        assert t.stage == Stage.IMPL
        assert t.finalize_regress_branch_head == "sha-original"
        assert t.finalize_regress_merge_conflict_detected is (measured is True)

    def test_requeue_manual_regress_from_review_skips_merge_measurement(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Only a FINALIZE-origin regress stamps the flag, so no other origin
        pays for the git probe."""
        from cw.dev_queue import requeue_ticket
        from cw.dev_queue.requeue import stage_gate as requeue_mod

        _write_client_yaml(tmp_config_dir, tmp_path)

        def _must_not_probe(_path: Path | None) -> bool | None:
            msg = "merge_in_progress probed on a non-FINALIZE regress"
            raise AssertionError(msg)

        monkeypatch.setattr(requeue_mod, "merge_in_progress", _must_not_probe)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-mcd-2")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="impl", allow_regress=True
        )

        assert result["regressed"] is True
        assert load_dev_queue().tasks[0].finalize_regress_merge_conflict_detected is (
            False
        )

    def test_requeue_from_awaiting_signoff_without_regress_flag_stage_target_forward_ok(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No --stage: re-runs the current stage from AWAITING_OPERATOR_SIGNOFF."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-req-3",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth")

        assert result["from_stage"] == "review"
        assert result["to_stage"] == "review"
        assert result["regressed"] is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    # -- Issue #1018: --from-cancelled requeue escape hatch -----------------

    def test_requeue_from_cancelled_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """CANCELLED row + from_cancelled=True -> PENDING at current stage."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-cancel-1",
            status=QueueItemStatus.CANCELLED,
        )
        task.stage_base_ref = "deadbeef"
        task.regress_attempts = 2
        # #1794: a latent per-arrival regress marker must not survive a
        # forward/same-stage requeue that resolves in the same lock.
        task.regressed_into_stage = Stage.IMPL
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", from_cancelled=True)

        assert result["from_stage"] == "impl"
        assert result["to_stage"] == "impl"
        assert result["from_cancelled_applied"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.stage_base_ref is None
        assert t.regress_attempts == 0
        assert t.regressed_into_stage is None

    def test_requeue_from_cancelled_flag_on_approvable_row_not_applied(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_cancelled=True passed defensively on an already-approvable
        (BLOCKED_ON_USER) row is a harmless no-op for the state gate, but
        from_cancelled_applied must be False — the CANCELLED branch never
        fired, so callers must not attribute the requeue to it."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-cancel-5",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", from_cancelled=True)

        assert result["from_cancelled_applied"] is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_from_cancelled_without_flag_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """CANCELLED row without from_cancelled=True raises RequeueStateError
        naming the --from-cancelled escape hatch."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-cancel-2",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="--from-cancelled"):
            requeue_ticket("GEN-500", "genhealth")

    def test_requeue_from_cancelled_flag_does_not_broaden_running(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_cancelled=True does not admit a RUNNING row (flag is narrow)."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-cancel-3",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER"):
            requeue_ticket("GEN-500", "genhealth", from_cancelled=True)

    def test_requeue_from_cancelled_regress_backward_rejected(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_cancelled=True + backward --stage on a CANCELLED row still
        fails: the regress gate is untouched and does not accept CANCELLED."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-cancel-4",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket(
                "GEN-500",
                "genhealth",
                stage_override="plan",
                allow_regress=True,
                from_cancelled=True,
            )

    def test_requeue_from_failed_without_flag_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """FAILED row without from_failed=True raises RequeueStateError
        naming the --from-failed escape hatch."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-failed-2",
            status=QueueItemStatus.FAILED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="--from-failed"):
            requeue_ticket("GEN-500", "genhealth")

    def test_requeue_from_failed_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """FAILED row + from_failed=True -> PENDING at current stage."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-failed-1",
            status=QueueItemStatus.FAILED,
        )
        task.regress_attempts = 2
        task.disposition = "abandoned"
        task.pr_url = "https://github.com/example/repo/pull/1"
        task.completed_at = datetime.now(UTC)
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", from_failed=True)

        assert result["from_stage"] == "impl"
        assert result["to_stage"] == "impl"
        assert result["from_failed_applied"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.stage_base_ref is None
        assert t.regress_attempts == 0
        assert t.disposition is None
        assert t.pr_url is None
        assert t.completed_at is None

    def test_requeue_from_failed_flag_does_not_broaden_running(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_failed=True does not admit a RUNNING row (flag is narrow)."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-failed-3",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER"):
            requeue_ticket("GEN-500", "genhealth", from_failed=True)

    def test_requeue_from_failed_flag_on_approvable_row_not_applied(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_failed=True passed defensively on an already-approvable
        (BLOCKED_ON_USER) row is a harmless no-op for the state gate, but
        from_failed_applied must be False — the FAILED branch never fired,
        so callers must not attribute the requeue to it."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-failed-5",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", from_failed=True)

        assert result["from_failed_applied"] is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_from_failed_regress_backward_rejected(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_failed=True + backward --stage on a FAILED row still fails:
        the regress gate is untouched and does not accept FAILED."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-failed-4",
            status=QueueItemStatus.FAILED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket(
                "GEN-500",
                "genhealth",
                stage_override="plan",
                allow_regress=True,
                from_failed=True,
            )

    # -- GitHub #2023: --from-completed requeue escape hatch ----------------

    def test_requeue_from_completed_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """COMPLETED row + from_completed=True -> PENDING at current stage,
        with attempt history preserved (not reset)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id="sess-completed-1",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
        )
        task.stage_base_ref = "deadbeef"
        task.regress_attempts = 2
        task.regressed_into_stage = Stage.FINALIZE
        task.attempts = 3
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", from_completed=True)

        assert result["from_stage"] == "finalize"
        assert result["to_stage"] == "finalize"
        assert result["from_completed_applied"] is True
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.stage_base_ref is None
        assert t.regress_attempts == 0
        assert t.regressed_into_stage is None
        # History preserved -- the crux of #2023: reusing the row rather than
        # deleting and re-adding it keeps attempts/cost history intact.
        assert t.attempts == 3

    def test_requeue_from_completed_flag_on_approvable_row_not_applied(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_completed=True passed defensively on an already-approvable
        (BLOCKED_ON_USER) row is a harmless no-op for the state gate, but
        from_completed_applied must be False — the COMPLETED branch never
        fired, so callers must not attribute the requeue to it."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-completed-5",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", from_completed=True)

        assert result["from_completed_applied"] is False
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_from_completed_without_flag_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """COMPLETED row without from_completed=True raises RequeueStateError
        naming the --from-completed escape hatch."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id="sess-completed-2",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="--from-completed"):
            requeue_ticket("GEN-500", "genhealth")

    def test_requeue_from_completed_flag_does_not_broaden_running(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_completed=True does not admit a RUNNING row (flag is narrow)."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess-completed-3",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER"):
            requeue_ticket("GEN-500", "genhealth", from_completed=True)

    def test_requeue_from_completed_regress_backward_rejected(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """from_completed=True + backward --stage on a COMPLETED row still
        fails: the regress gate is untouched and does not accept COMPLETED."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id="sess-completed-4",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket(
                "GEN-500",
                "genhealth",
                stage_override="impl",
                allow_regress=True,
                from_completed=True,
            )

    # -- #1681: impl-bypass plan-availability guard -------------------------

    def test_requeue_stage_impl_bypass_worktree_missing_and_no_tracker_plan_raises(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No worktree on disk, no reviewed tracker comment -> refuse."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        missing_wt = tmp_path / "no-such-worktree"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: missing_wt,
        )
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError) as exc_info:
            requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        msg = str(exc_info.value)
        assert "GEN-500" in msg
        assert ".cw/plan.md" in msg

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.PLAN
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_requeue_stage_impl_bypass_worktree_wrong_branch_and_no_tracker_plan_raises(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Worktree dir exists but is checked out on a foreign branch -> refuse.

        Mirrors create_worktree's own stale-worktree refusal (#402/#404):
        a directory that merely exists must not be trusted as "the plan is
        there" without also proving it's the expected branch.
        """
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "stale-worktree"
        wt_path.mkdir()
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: "some-other-branch",
        )
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-2")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket("GEN-500", "genhealth", stage_override="impl")

    def test_requeue_stage_impl_bypass_worktree_missing_plan_md_raises(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Worktree exists on the right branch but has no .cw/plan.md -> refuse."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "reused-worktree"
        wt_path.mkdir()
        branch = "dev/GEN-500"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: branch,
        )
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-3")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket("GEN-500", "genhealth", stage_override="impl")

    def test_requeue_stage_impl_bypass_worktree_has_valid_plan_md_succeeds(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reused worktree with a validly-marked .cw/plan.md -> succeeds, and
        the tracker network call is never made (common reused-worktree path
        must stay zero-network-cost)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "reused-worktree"
        cw_dir = wt_path / ".cw"
        cw_dir.mkdir(parents=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        branch = "dev/GEN-500"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: branch,
        )

        def _fail_if_called(_ticket_id: str, **_kwargs: object) -> str | None:
            msg = "fetch_approved_plan_comment must not be called on the local-hit path"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
            _fail_if_called,
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-4")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        assert result["to_stage"] == "impl"

    def test_requeue_stage_impl_bypass_tracker_fallback_recovers_succeeds(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No local worktree, but the tracker carries a reviewed plan comment
        -> the tracker-fallback recovers it and the requeue succeeds."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        missing_wt = tmp_path / "no-such-worktree"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: missing_wt,
        )
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-5")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        assert result["to_stage"] == "impl"

    def test_requeue_stage_impl_bypass_tracker_unmarked_comment_raises(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A tracker comment with no signoff markers doesn't count as reviewed
        -- proves the guard uses _plan_body_signoff_ok, not a bare "comment
        exists" check."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        missing_wt = tmp_path / "no-such-worktree"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: missing_wt,
        )
        stub_fetch_plan(
            monkeypatch,
            plan_body(spec=False),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-6")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError):
            requeue_ticket("GEN-500", "genhealth", stage_override="impl")

    # -- #1906: honest tracker gate for the impl-bypass plan-availability
    # guard -- fetch_approved_plan_comment is GitHub-only; skip the call
    # (and the misleading "was found on the tracker" claim) when the
    # resolved tracker is positively known to be non-GitHub. -------------

    def _assert_fetch_approved_plan_comment_not_called(
        self, _ticket_id: str, **_kwargs: object
    ) -> str | None:
        msg = (
            "fetch_approved_plan_comment must not be called for a"
            " known non-GitHub tracker"
        )
        raise AssertionError(msg)

    def test_requeue_stage_impl_bypass_honest_for_non_github_tracker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A Linear-tracked client's impl-bypass guard never calls the
        GitHub-only fetch_approved_plan_comment -- it isn't the right
        tracker to ask -- and the resulting refusal message must not claim
        the tracker was checked for a reviewed plan comment, since it
        wasn't."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        _write_project_config_yaml(
            tmp_path / "ws", "tracking:\n  primary:\n    system: linear\n"
        )
        missing_wt = tmp_path / "no-such-worktree"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: missing_wt,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
            self._assert_fetch_approved_plan_comment_not_called,
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-7a")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError) as exc_info:
            requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        msg = str(exc_info.value)
        assert "was found on the tracker" not in msg
        assert "linear" in msg
        assert "GEN-500" in msg

    def test_requeue_stage_impl_bypass_github_tracker_message_unchanged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression: a github-issues (or unconfigured) tracker's refusal
        message is byte-identical to the pre-#1906 text -- the GitHub/
        default path is untouched."""
        from cw.dev_queue import requeue_ticket
        from cw.dev_queue.lifecycle import _PLAN_SOUNDNESS_MARKER, _PLAN_SPEC_MARKER
        from cw.exceptions import RequeueStageError

        _write_client_yaml(tmp_config_dir, tmp_path)
        missing_wt = tmp_path / "no-such-worktree"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: missing_wt,
        )
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-7c")
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(RequeueStageError) as exc_info:
            requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        wt_path = missing_wt
        expected = (
            f"Cannot requeue ticket 'GEN-500' to stage 'impl':"
            f" no approved plan is available. '{wt_path / '.cw' / 'plan.md'}'"
            " is missing or stale, and no reviewed plan comment"
            f" ('{_PLAN_SPEC_MARKER}' + '{_PLAN_SOUNDNESS_MARKER}')"
            " was found on the tracker. Let Stage 1 (plan) run and post its"
            " approved plan first, or requeue at --stage plan instead."
            " To re-run planning:"
            " `cw dev-queue requeue GEN-500 -c genhealth --stage plan`."
        )
        assert str(exc_info.value) == expected

    def test_requeue_same_stage_at_impl_unaffected(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same-stage requeue at impl performs no worktree/tracker check at all
        -- the guard is scoped to genuine forward bypass of plan, not every
        touch of the impl stage."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)

        def _fail_if_called(*_args: object, **_kwargs: object) -> Path:
            msg = "worktree_path_for must not be called for a same-stage requeue"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for", _fail_if_called
        )
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess-bypass-7")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="impl")

        assert result["to_stage"] == "impl"

    def test_requeue_forward_to_review_or_finalize_unaffected(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Forward requeue targeting review or finalize (not impl) performs no
        worktree/tracker check -- the guard is scoped to target_stage ==
        Stage.IMPL only (review/finalize degrade gracefully on a missing
        plan; see #1681 Decisions)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)

        def _fail_if_called(*_args: object, **_kwargs: object) -> Path:
            msg = "worktree_path_for must not be called for a review/finalize target"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for", _fail_if_called
        )

        task_review = _make_blocked_task(
            ticket_id="GEN-503", stage=Stage.PLAN, session_id="sess-bypass-8a"
        )
        save_dev_queue(DevQueueStore(tasks=[task_review]))
        result_review = requeue_ticket("GEN-503", "genhealth", stage_override="review")
        assert result_review["to_stage"] == "review"

        task_finalize = _make_blocked_task(
            ticket_id="GEN-504", stage=Stage.PLAN, session_id="sess-bypass-8b"
        )
        save_dev_queue(DevQueueStore(tasks=[task_finalize]))
        result_finalize = requeue_ticket(
            "GEN-504", "genhealth", stage_override="finalize"
        )
        assert result_finalize["to_stage"] == "finalize"

    # -- #1286: allow_tracker_fallback -- lets the automatic dispatch-time
    # caller (claim.py) skip the network-bound tracker fallback while leaving
    # the manual CLI's default behavior byte-identical. -------------------

    def test_impl_bypass_plan_available_no_tracker_fallback_skips_network_on_local_miss(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No worktree/plan.md locally, allow_tracker_fallback=False -> the
        tracker (resolve_tracker + fetch_approved_plan_comment) is never
        consulted at all -- the whole point of the flag on dispatch's hot
        per-claim path."""
        from cw.config import get_client
        from cw.dev_queue.requeue import (
            _impl_bypass_plan_available,
            _ImplBypassPlanCheck,
        )

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "reused-worktree"
        wt_path.mkdir()
        branch = "dev/GEN-500"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: branch,
        )

        def _fail_if_called(*_args: object, **_kwargs: object) -> str | None:
            msg = "resolve_tracker/fetch_approved_plan_comment must not be called"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.resolve_tracker", _fail_if_called
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
            _fail_if_called,
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-9a")
        client_cfg = get_client("genhealth")

        result = _impl_bypass_plan_available(
            task, client_cfg, allow_tracker_fallback=False
        )

        assert result == _ImplBypassPlanCheck(
            False, tracker_checked=False, tracker=None
        )

    def test_impl_bypass_plan_available_default_still_falls_back_to_tracker(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No allow_tracker_fallback arg at all -> default (True) preserves the
        existing manual-CLI behavior: the tracker fallback still runs and can
        recover an approved plan comment."""
        from cw.config import get_client
        from cw.dev_queue.requeue import _impl_bypass_plan_available

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "reused-worktree"
        wt_path.mkdir()
        branch = "dev/GEN-500"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: branch,
        )
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-9b")
        client_cfg = get_client("genhealth")

        result = _impl_bypass_plan_available(task, client_cfg)

        assert result.available is True
        assert result.tracker_checked is True

    def test_impl_bypass_plan_available_scopes_tracker_fetch_to_client_repo(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The tracker fallback reads the ticket's own client repo, not ambient
        CWD (#2884): the cwd passed is ``_git_dir(client_cfg)``."""
        from cw.config import get_client
        from cw.dev_queue.requeue import _impl_bypass_plan_available
        from cw.worktree import _git_dir

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "reused-worktree"
        wt_path.mkdir()
        repo_path = tmp_path / "client-repo"
        repo_path.mkdir()
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: "dev/GEN-500",
        )
        seen_cwds: list[Path | None] = []

        def _fake_fetch(_ticket_id: str, *, cwd: Path | None = None) -> str:
            seen_cwds.append(cwd)
            return plan_body()

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment", _fake_fetch
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-cwd")
        client_cfg = get_client("genhealth").model_copy(update={"repo_path": repo_path})

        result = _impl_bypass_plan_available(task, client_cfg)

        assert result.tracker_checked is True
        assert seen_cwds == [_git_dir(client_cfg)]
        assert seen_cwds == [repo_path]

    def test_impl_bypass_plan_available_local_hit_ignores_fallback_flag(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A valid signed-off .cw/plan.md is present -> the local-hit fast path
        returns True and never consults the tracker, regardless of
        allow_tracker_fallback -- the flag only affects the fallback, not the
        local-hit short-circuit."""
        from cw.config import get_client
        from cw.dev_queue.requeue import _impl_bypass_plan_available

        _write_client_yaml(tmp_config_dir, tmp_path)
        wt_path = tmp_path / "reused-worktree"
        cw_dir = wt_path / ".cw"
        cw_dir.mkdir(parents=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        branch = "dev/GEN-500"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: wt_path,
        )
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard._checked_out_branch",
            lambda _wt_path: branch,
        )

        def _fail_if_called(_ticket_id: str, **_kwargs: object) -> str | None:
            msg = "fetch_approved_plan_comment must not be called on the local-hit path"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
            _fail_if_called,
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-bypass-9c")
        client_cfg = get_client("genhealth")

        result = _impl_bypass_plan_available(
            task, client_cfg, allow_tracker_fallback=False
        )

        assert result.available is True

    # -- #2695: reset_attempts -------------------------------------------------

    @staticmethod
    def _seed_counted(
        *,
        unproductive_attempts: int,
        disposition: str | None = "attempt_cap_blocked",
        stage: Stage = Stage.PLAN,
        status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    ) -> TicketTask:
        task = _make_blocked_task(
            stage=stage,
            session_id="sess-reset",
            status=status,
            disposition=disposition,
            scope_hint="large",
            lane="fast",
        )
        task.unproductive_attempts = unproductive_attempts
        task.attempts = 12
        task.priority = 7
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    @staticmethod
    def _reset_keys(result: dict[str, str | bool | int]) -> tuple[object, ...]:
        return (
            result["attempts_reset"],
            result["prior_unproductive_attempts"],
            result["attempts_reset_was_capped"],
        )

    def test_reset_attempts_zeroes_only_the_ceiling_counter(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(unproductive_attempts=10)

        result = requeue_ticket("GEN-500", "genhealth", reset_attempts=True)

        assert self._reset_keys(result) == (True, 10, True)
        t = load_dev_queue().tasks[0]
        assert t.status == QueueItemStatus.PENDING
        assert t.unproductive_attempts == 0
        assert t.attempts == 12
        assert t.lane == "fast"
        assert t.priority == 7
        assert t.scope_hint == "large"
        # The capped fact was read before the transition cleared it.
        assert t.disposition is None

    @pytest.mark.parametrize(
        ("unproductive_attempts", "disposition", "expected"),
        [
            (10, "attempt_cap_blocked", (True, 10, True)),
            (0, "attempt_cap_blocked", (True, 0, True)),
            (3, "abandoned", (True, 3, False)),
        ],
    )
    def test_reset_attempts_result_matrix(
        self,
        unproductive_attempts: int,
        disposition: str,
        expected: tuple[object, ...],
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(
            unproductive_attempts=unproductive_attempts, disposition=disposition
        )

        result = requeue_ticket("GEN-500", "genhealth", reset_attempts=True)

        assert self._reset_keys(result) == expected
        assert load_dev_queue().tasks[0].unproductive_attempts == 0

    def test_default_leaves_the_counters_alone(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(unproductive_attempts=4)

        result = requeue_ticket("GEN-500", "genhealth")

        assert self._reset_keys(result) == (False, 0, False)
        t = load_dev_queue().tasks[0]
        assert t.unproductive_attempts == 4
        assert t.attempts == 12

    def test_reset_attempts_with_allow_regress(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(unproductive_attempts=6, stage=Stage.REVIEW)

        result = requeue_ticket(
            "GEN-500",
            "genhealth",
            stage_override="impl",
            allow_regress=True,
            reset_attempts=True,
        )

        assert result["regressed"] is True
        assert self._reset_keys(result) == (True, 6, True)
        assert load_dev_queue().tasks[0].unproductive_attempts == 0

    def test_reset_attempts_with_from_failed(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(
            unproductive_attempts=5,
            disposition="abandoned",
            stage=Stage.IMPL,
            status=QueueItemStatus.FAILED,
        )

        result = requeue_ticket(
            "GEN-500", "genhealth", from_failed=True, reset_attempts=True
        )

        assert result["from_failed_applied"] is True
        assert self._reset_keys(result) == (True, 5, False)
        assert load_dev_queue().tasks[0].unproductive_attempts == 0

    @pytest.mark.parametrize(
        ("stage", "stage_override", "allow_regress"),
        [
            (Stage.PLAN, None, False),
            (Stage.PLAN, "review", False),
            (Stage.REVIEW, "impl", True),
        ],
        ids=["same_stage", "forward_advance", "regress"],
    )
    def test_transition_event_reports_the_reset_counter(
        self,
        stage: Stage,
        stage_override: str | None,
        allow_regress: bool,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """R2: the reset precedes every transition, so no event is stale."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(unproductive_attempts=9, stage=stage)
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )

        requeue_ticket(
            "GEN-500",
            "genhealth",
            stage_override=stage_override,
            allow_regress=allow_regress,
            reset_attempts=True,
        )

        assert events
        assert [payload["unproductive_attempts"] for _, payload, _ in events] == [
            0
        ] * len(events)

    def test_raise_after_the_reset_discards_it(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(
            unproductive_attempts=8,
            disposition=None,
            status=QueueItemStatus.RUNNING,
        )

        with pytest.raises(RequeueStateError):
            requeue_ticket("GEN-500", "genhealth", reset_attempts=True)

        assert load_dev_queue().tasks[0].unproductive_attempts == 8

    def test_idempotent_pending_noop_ignores_reset_attempts(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_counted(
            unproductive_attempts=4, disposition=None, status=QueueItemStatus.PENDING
        )
        before = load_dev_queue().model_dump()

        result = requeue_ticket(
            "GEN-500", "genhealth", idempotent_pending=True, reset_attempts=True
        )

        assert result["already_pending"] is True
        assert self._reset_keys(result) == (False, 0, False)
        assert load_dev_queue().model_dump() == before

    # -- #2717: gate-block backoff wait ---------------------------------------

    @staticmethod
    def _gate_park(tmp_path: Path) -> TicketTask:
        with freeze_time("2026-07-16 12:00:00"):
            return park_via_routing(
                "GEN-500",
                "genhealth",
                tmp_path / "ws",
                "merge_gate_blocked",
                gate_blocked_last_result(),
            )

    def test_requeue_clears_gate_block_wait_keeps_count(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        parked = self._gate_park(tmp_path)
        assert parked.next_eligible_at is not None

        requeue_ticket("GEN-500", "genhealth")

        t = load_dev_queue().tasks[0]
        assert t.status == QueueItemStatus.PENDING
        assert t.next_eligible_at is None
        assert t.gate_block is not None
        assert t.gate_block.count == 1

    def test_requeue_leaves_spawn_error_wait_without_gate_block(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        window = datetime.now(UTC) + timedelta(seconds=30)
        task = _make_blocked_task()
        task.spawn_error_count = 2
        task.next_eligible_at = window
        save_dev_queue(DevQueueStore(tasks=[task]))

        requeue_ticket("GEN-500", "genhealth")

        assert load_dev_queue().tasks[0].next_eligible_at == window

    def test_requeue_leaves_usage_limit_window_over_gate_wait(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._gate_park(tmp_path)
        store = load_dev_queue()
        later = datetime(2026, 7, 16, 18, 0, tzinfo=UTC)
        store.tasks[0].next_eligible_at = later
        save_dev_queue(store)

        requeue_ticket("GEN-500", "genhealth")

        t = load_dev_queue().tasks[0]
        assert t.next_eligible_at == later
        assert t.gate_block is not None

    def test_requeue_keeps_wait_after_a_non_gate_outcome(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2717 Assumption 7 (documented, not changed): a later non-gate
        outcome drops the record but keeps the wait, so requeue no longer
        recognises the wait as the gate's own."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        parked = self._gate_park(tmp_path)
        wait = parked.next_eligible_at
        park_via_routing(
            "GEN-500",
            "genhealth",
            tmp_path / "ws",
            "blocked",
            {
                "status": "blocked",
                "blocker": {"stage": "stage2_impl", "reason": "agent_block"},
            },
            task=parked,
        )
        assert load_dev_queue().tasks[0].gate_block is None

        requeue_ticket("GEN-500", "genhealth")

        t = load_dev_queue().tasks[0]
        assert t.next_eligible_at == wait
        assert t.gate_block is None


# ---------------------------------------------------------------------------
# TestRequeueLiveSessionGuard — #2275 refuse requeue while a session is live
# ---------------------------------------------------------------------------

# 8-char hex: session_daemon_liveness only treats a surface_ref of the daemon
# short-id shape as a native daemon surface.
_LIVE_SURFACE_REF = "abcd1234"


def _seed_live_ticket_session(
    ticket_id: str = "GEN-500",
    client: str = "genhealth",
    *,
    session_id: str = "sess-stray",
    surface_ref: str = _LIVE_SURFACE_REF,
    last_result: dict[str, object] | None = None,
    worktree_path: Path | None = None,
) -> Session:
    """Append a daemon session named for *ticket_id* to state and return it.

    The session is deliberately unbound: no dev-queue row's ``session_id``
    points at it (the #2275 shape). *last_result* and *worktree_path* are
    forwarded only when given (#2517); a *last_result* without a
    *worktree_path* raises, so a marker session never reads the host-global
    default worktree (N5).
    """
    from cw.config import load_state, save_state
    from cw.models import LastResultSource

    if last_result is not None and worktree_path is None:
        msg = "a last_result session needs a tmp worktree_path (N5)"
        raise ValueError(msg)
    overrides: dict[str, object] = {}
    if last_result is not None:
        overrides["last_result"] = last_result
        overrides["last_result_source"] = LastResultSource.EMIT_CLI
    if worktree_path is not None:
        overrides["worktree_path"] = worktree_path
    session = _make_daemon_session(
        id=session_id,
        name=f"{client}/auto-dev/{ticket_id}",
        client=client,
        surface_ref=surface_ref,
        **overrides,
    )
    state = load_state()
    state.sessions.append(session)
    save_state(state)
    return session


def _fake_daemon_with_live(*short_ids: str) -> FakeNativeDaemonClient:
    from cw.native_daemon import FakeNativeDaemonClient

    fake = FakeNativeDaemonClient()
    fake._live = set(short_ids)
    return fake


class TestRequeueLiveSessionGuard:
    """requeue_ticket refuses while a daemon-live session exists (#2275)."""

    def _seed_parked_review_row(self) -> None:
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-dead-review",
            disposition="review_health_gate",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

    def test_requeue_refuses_when_live_session_exists_for_ticket(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueLiveSessionError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        _seed_live_ticket_session()
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)

        with pytest.raises(RequeueLiveSessionError):
            requeue_ticket(
                "GEN-500", "genhealth", stage_override="finalize", native_daemon=fake
            )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.REVIEW
        assert t.session_id == "sess-dead-review"

    def test_requeue_live_session_error_names_the_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueLiveSessionError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        stray = _seed_live_ticket_session()
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)

        with pytest.raises(RequeueLiveSessionError) as excinfo:
            requeue_ticket("GEN-500", "genhealth", native_daemon=fake)

        assert stray.id in str(excinfo.value)
        assert stray.name in str(excinfo.value)
        assert f"cw spawn close {stray.id} --requeue" in str(excinfo.value)
        assert excinfo.value.session_ids == (stray.id,)

    def test_requeue_proceeds_when_no_live_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        _seed_live_ticket_session()
        fake = _fake_daemon_with_live()

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="finalize", native_daemon=fake
        )

        assert result["to_stage"] == "finalize"
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.FINALIZE

    def test_requeue_live_session_guard_ignores_different_client(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        _seed_live_ticket_session(client="other-client")
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)

        result = requeue_ticket("GEN-500", "genhealth", native_daemon=fake)

        assert result["to_stage"] == "review"
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_regress_also_refused_when_live_session_exists(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueLiveSessionError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        _seed_live_ticket_session()
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)

        with pytest.raises(RequeueLiveSessionError):
            requeue_ticket(
                "GEN-500",
                "genhealth",
                stage_override="impl",
                allow_regress=True,
                native_daemon=fake,
            )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.REVIEW

    def test_requeue_ignore_session_ids_excludes_named_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        live = _seed_live_ticket_session()
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)

        result = requeue_ticket(
            "GEN-500",
            "genhealth",
            native_daemon=fake,
            ignore_session_ids=frozenset({live.id}),
        )

        assert result["to_stage"] == "review"
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING


def _assert_roster_unreadable_refusal(
    message: str, roster_path: Path, ticket_id: str = "GEN-500"
) -> None:
    """The operator-specified fail-closed message, remediation included."""
    assert (
        f"daemon roster unreadable at {roster_path};"
        f" cannot rule out a live session for #{ticket_id}"
    ) in message
    assert "fix the roster" in message
    assert "cw spawn close <sid> --requeue" in message


class TestRequeueRosterUnreadableGuard:
    """The live-session guard fails closed on an unreadable roster (#2275,
    review round 1), matching #2213's ``live_home_reason`` split: unreadable
    or malformed refuses; absent proceeds."""

    def _seed_parked_review_row(self) -> None:
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-dead-review",
            disposition="review_health_gate",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

    def _assert_row_untouched(self) -> None:
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.stage == Stage.REVIEW
        assert t.session_id == "sess-dead-review"

    def test_unreadable_roster_refuses_even_with_no_known_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueLiveSessionError, RequeueRosterUnreadableError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        fake = _fake_daemon_with_live()
        fake.roster_unreadable = True

        with pytest.raises(RequeueRosterUnreadableError) as excinfo:
            requeue_ticket("GEN-500", "genhealth", native_daemon=fake)

        # Same refusal family, so every existing live-session catcher inherits it.
        assert isinstance(excinfo.value, RequeueLiveSessionError)
        assert excinfo.value.session_ids == ()
        assert excinfo.value.roster_path == fake.roster_path
        _assert_roster_unreadable_refusal(str(excinfo.value), fake.roster_path)
        self._assert_row_untouched()

    def test_unreadable_roster_refuses_even_when_session_is_ignored(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """``ignore_session_ids`` exempts one known session, not the unknown
        rest an unreadable roster cannot rule out."""
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueRosterUnreadableError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        live = _seed_live_ticket_session()
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)
        fake.roster_unreadable = True

        with pytest.raises(RequeueRosterUnreadableError):
            requeue_ticket(
                "GEN-500",
                "genhealth",
                native_daemon=fake,
                ignore_session_ids=frozenset({live.id}),
            )

        self._assert_row_untouched()

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(OSError("roster gone sideways"), id="oserror"),
            pytest.param(ValueError("roster bytes"), id="valueerror"),
        ],
    )
    def test_roster_read_raising_refuses(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueRosterUnreadableError

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        fake = _fake_daemon_with_live()

        def _raise() -> set[str] | None:
            raise error

        monkeypatch.setattr(fake, "list_live_session_short_ids_fail_closed", _raise)

        with pytest.raises(RequeueRosterUnreadableError) as excinfo:
            requeue_ticket("GEN-500", "genhealth", native_daemon=fake)

        _assert_roster_unreadable_refusal(str(excinfo.value), fake.roster_path)
        assert excinfo.value.__cause__ is error
        self._assert_row_untouched()

    def test_real_client_malformed_roster_refuses_naming_the_path(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueRosterUnreadableError
        from cw.native_daemon import RealNativeDaemonClient

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        roster = tmp_path / "roster.json"
        roster.write_text("{not json", encoding="utf-8")

        with pytest.raises(RequeueRosterUnreadableError) as excinfo:
            requeue_ticket(
                "GEN-500",
                "genhealth",
                native_daemon=RealNativeDaemonClient(roster_path=roster),
            )

        _assert_roster_unreadable_refusal(str(excinfo.value), roster)
        self._assert_row_untouched()

    def test_real_client_absent_roster_proceeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No roster file means no daemon, so no live sessions: proceed."""
        from cw.dev_queue import requeue_ticket
        from cw.native_daemon import RealNativeDaemonClient

        _write_client_yaml(tmp_config_dir, tmp_path)
        self._seed_parked_review_row()
        _seed_live_ticket_session()

        result = requeue_ticket(
            "GEN-500",
            "genhealth",
            native_daemon=RealNativeDaemonClient(
                roster_path=tmp_path / "absent" / "roster.json"
            ),
        )

        assert result["to_stage"] == "review"
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_classify_tags_roster_unreadable_distinctly(self) -> None:
        from pathlib import Path

        from cw.dev_queue import classify_requeue_live_session_error
        from cw.exceptions import RequeueLiveSessionError, RequeueRosterUnreadableError

        unreadable = RequeueRosterUnreadableError("unreadable", roster_path=Path("/r"))
        live = RequeueLiveSessionError("live", session_ids=("s1",))

        assert classify_requeue_live_session_error(unreadable) == (
            "skipped_roster_unreadable",
            "unreadable",
        )
        assert classify_requeue_live_session_error(live) == (
            "skipped_live_session",
            "live",
        )


# ---------------------------------------------------------------------------
# TestPrecheckRequeue — #2517 lock-free prediction of requeue_ticket refusals
# ---------------------------------------------------------------------------

# (row status, row stage, requeue kwargs, expected exception class name)
_PRECHECK_REFUSALS: list[
    tuple[QueueItemStatus | None, Stage, dict[str, object], str]
] = [
    (None, Stage.REVIEW, {}, "CwError"),
    (QueueItemStatus.PENDING, Stage.REVIEW, {}, "RequeueStateError"),
    (
        QueueItemStatus.BLOCKED_ON_USER,
        Stage.REVIEW,
        {"allow_regress": True},
        "RequeueStageError",
    ),
    (
        QueueItemStatus.BLOCKED_ON_USER,
        Stage.REVIEW,
        {"stage_override": "plan"},
        "RequeueStageError",
    ),
    (
        QueueItemStatus.COMPLETED,
        Stage.REVIEW,
        {"stage_override": "impl", "allow_regress": True},
        "RequeueStageError",
    ),
    (
        QueueItemStatus.BLOCKED_ON_USER,
        Stage.REVIEW,
        {"stage_override": "harden"},
        "RequeueStageError",
    ),
    (QueueItemStatus.CANCELLED, Stage.REVIEW, {}, "RequeueStateError"),
]


class TestPrecheckRequeue:
    """``precheck_requeue`` raises exactly what ``requeue_ticket`` would (#2517)."""

    def _seed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        status: QueueItemStatus | None,
        stage: Stage,
    ) -> None:
        _write_client_yaml(tmp_config_dir, tmp_path)
        tasks = (
            []
            if status is None
            else [_make_blocked_task(stage=stage, status=status, session_id="s-row")]
        )
        save_dev_queue(DevQueueStore(tasks=tasks))

    @pytest.mark.parametrize(
        ("status", "stage", "kwargs", "expected"), _PRECHECK_REFUSALS
    )
    @pytest.mark.parametrize("entry", ["precheck_requeue", "requeue_ticket"])
    def test_same_refusal_as_requeue_ticket(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        status: QueueItemStatus | None,
        stage: Stage,
        kwargs: dict[str, object],
        expected: str,
        entry: str,
    ) -> None:
        """The drift guard: each input refuses identically through both."""
        import cw.dev_queue
        import cw.exceptions

        self._seed(tmp_config_dir, tmp_path, status, stage)
        fn = getattr(cw.dev_queue, entry)

        with pytest.raises(getattr(cw.exceptions, expected)) as excinfo:
            fn("GEN-500", "genhealth", native_daemon=_fake_daemon_with_live(), **kwargs)

        assert type(excinfo.value).__name__ == expected

    @pytest.mark.parametrize("entry", ["precheck_requeue", "requeue_ticket"])
    def test_live_session_refuses_unless_ignored(
        self, tmp_config_dir: Path, tmp_path: Path, entry: str
    ) -> None:
        import cw.dev_queue
        from cw.exceptions import RequeueLiveSessionError

        self._seed(
            tmp_config_dir, tmp_path, QueueItemStatus.BLOCKED_ON_USER, Stage.IMPL
        )
        live = _seed_live_ticket_session()
        fn = getattr(cw.dev_queue, entry)

        with pytest.raises(RequeueLiveSessionError):
            fn(
                "GEN-500",
                "genhealth",
                native_daemon=_fake_daemon_with_live(_LIVE_SURFACE_REF),
            )
        fn(
            "GEN-500",
            "genhealth",
            native_daemon=_fake_daemon_with_live(_LIVE_SURFACE_REF),
            ignore_session_ids=frozenset({live.id}),
        )

    @pytest.mark.parametrize(
        ("status", "flag"),
        [
            (QueueItemStatus.CANCELLED, "from_cancelled"),
            (QueueItemStatus.FAILED, "from_failed"),
            (QueueItemStatus.COMPLETED, "from_completed"),
            (QueueItemStatus.AWAITING_OPERATOR_SIGNOFF, None),
        ],
    )
    def test_accepts_opted_in_terminal_rows_and_writes_nothing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: QueueItemStatus,
        flag: str | None,
    ) -> None:
        from cw.dev_queue import precheck_requeue

        def _no_event(*_args: object, **_kwargs: object) -> None:
            pytest.fail("precheck_requeue must not record an event")

        monkeypatch.setattr("cw.dev_queue.requeue.core.record_event", _no_event)
        self._seed(tmp_config_dir, tmp_path, status, Stage.REVIEW)
        before = load_dev_queue().model_dump()
        # *flag* is one of the opt-in names this case is parametrized with.
        flags = cast("_TerminalOptIns", {flag: True} if flag is not None else {})

        precheck_requeue(
            "GEN-500",
            "genhealth",
            "finalize",
            native_daemon=_fake_daemon_with_live(),
            **flags,
        )
        if status is QueueItemStatus.AWAITING_OPERATOR_SIGNOFF:
            # A parked row also passes the regress gate.
            precheck_requeue(
                "GEN-500",
                "genhealth",
                "impl",
                allow_regress=True,
                native_daemon=_fake_daemon_with_live(),
            )

        assert load_dev_queue().model_dump() == before


# ---------------------------------------------------------------------------
# TestRequeueReviewDeliveryDegrade — #1730 degrade-loudly, never raise
# ---------------------------------------------------------------------------

_SYNTHETIC_BACKEND = "opencode"


def _stub_review_backend(
    monkeypatch: pytest.MonkeyPatch, backend: str, tracker: str | None
) -> None:
    """Pin the REVIEW-stage backend/tracker _review_reentry_deliverable resolves.

    Patched at the ORIGIN modules (``cw.executor`` / ``cw.tracker``), not at
    ``cw.dev_queue.requeue``: the helper imports both function-locally on every
    call, so ``cw.dev_queue.requeue`` has no module attribute of either name to
    patch and a patch there would silently no-op (#1730 plan, Phase 1 item 2).
    """
    from cw.models import StageExecutorConfig

    monkeypatch.setattr(
        "cw.executor.resolve_executor_config",
        lambda *_a, **_kw: StageExecutorConfig(backend=backend),
    )
    monkeypatch.setattr("cw.tracker.resolve_tracker", lambda *_a, **_kw: tracker)


class TestRequeueReviewDeliveryDegrade:
    """A REVIEW-stage requeue that cannot deliver operator comments degrades
    loudly (event) and proceeds — it never raises (#1730, comment 6 A2)."""

    def test_requeue_into_review_with_undeliverable_backend_degrades_not_raises(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, _SYNTHETIC_BACKEND, "github-issues")
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-degrade-1")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "review"
        assert len(events) == 1
        _etype, payload, corr = events[0]
        assert corr == "GEN-500"
        assert _SYNTHETIC_BACKEND in str(payload["reason"])
        assert payload["backend"] == _SYNTHETIC_BACKEND
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_into_review_with_codex_backend_and_non_github_tracker_degrades(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """codex + a non-github tracker cannot deliver comments — degrade, and
        thread the resolved backend/tracker verbatim into the payload."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, "codex", "linear")
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-degrade-2")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "review"
        assert len(events) == 1
        _etype, payload, _corr = events[0]
        assert payload["backend"] == "codex"
        assert payload["tracker"] == "linear"
        assert "github-issues" in str(payload["reason"])

    def test_requeue_into_review_with_codex_backend_and_github_tracker_no_degrade(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Regression guard: codex + github-issues CAN deliver — no event."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, "codex", "github-issues")
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-degrade-3")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "review"
        assert events == []

    def test_requeue_into_review_with_claude_native_backend_never_degrades(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """claude-native inlines comments into every reviewer prompt regardless
        of tracker — it never consults the tracker to decide deliverability."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, "claude-native", None)
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-degrade-4")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "review"
        assert events == []

    def test_requeue_forward_bypass_into_review_also_checked(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The check keys off the RESOLVED to_stage, so a forward bypass
        plan -> review is covered too, not only a same-stage requeue."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, "codex", "linear")
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-degrade-5")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket("GEN-500", "genhealth", stage_override="review")

        assert result["to_stage"] == "review"
        assert len(events) == 1

    def test_requeue_regress_into_review_from_finalize_also_checked(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A backward --regress finalize -> review is covered too."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, "codex", "linear")
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task = _make_blocked_task(stage=Stage.FINALIZE, session_id="sess-degrade-6")
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "GEN-500", "genhealth", stage_override="review", allow_regress=True
        )

        assert result["to_stage"] == "review"
        assert result["regressed"] is True
        assert len(events) == 1

    def test_requeue_to_impl_or_finalize_unaffected(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Non-REVIEW targets never run the delivery check, whatever the
        backend resolves to — no event, no exception."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        _stub_review_backend(monkeypatch, _SYNTHETIC_BACKEND, "linear")
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        events = capture_events(
            "cw.dev_queue.requeue.core",
            OrchestratorEventType.REQUEUE_REVIEW_DELIVERY_DEGRADED,
        )
        task_impl = _make_blocked_task(
            ticket_id="GEN-510", stage=Stage.PLAN, session_id="sess-degrade-7a"
        )
        save_dev_queue(DevQueueStore(tasks=[task_impl]))
        assert (
            requeue_ticket("GEN-510", "genhealth", stage_override="impl")["to_stage"]
            == "impl"
        )

        task_fin = _make_blocked_task(
            ticket_id="GEN-511", stage=Stage.PLAN, session_id="sess-degrade-7b"
        )
        save_dev_queue(DevQueueStore(tasks=[task_fin]))
        assert (
            requeue_ticket("GEN-511", "genhealth", stage_override="finalize")[
                "to_stage"
            ]
            == "finalize"
        )

        assert events == []


# ---------------------------------------------------------------------------
# TestSelectHeldTickets / TestDrainHeldTickets — RFC 0011 A4 (#1161)
# ---------------------------------------------------------------------------


def _requeue_that_fails_for(
    failing_ticket_id: str,
) -> Callable[..., dict[str, str | bool | int]]:
    """Build a requeue_ticket fake that raises RequeueStateError for one ticket.

    Delegates to the real requeue_ticket for every other ticket id. Shared by
    the drain partial-failure tests (TestDrainHeldTickets, TestCLIDevQueueDrain)
    so the three call sites can't drift out of sync (#1161 review).
    """
    from cw.dev_queue.requeue import requeue_ticket as real_requeue_ticket
    from cw.exceptions import RequeueStateError

    def _fake_requeue_ticket(
        ticket_id: str,
        client_name: str,
        stage_override: str | None = None,
        *,
        allow_regress: bool = False,
        from_cancelled: bool = False,
        from_failed: bool = False,
    ) -> dict[str, str | bool | int]:
        if ticket_id == failing_ticket_id:
            msg = "status raced away from BLOCKED_ON_USER"
            raise RequeueStateError(msg)
        return real_requeue_ticket(
            ticket_id,
            client_name,
            stage_override,
            allow_regress=allow_regress,
            from_cancelled=from_cancelled,
            from_failed=from_failed,
        )

    return _fake_requeue_ticket


class TestSelectHeldTickets:
    """Tests for select_held_tickets()."""

    def test_selects_only_held_disposition_rows(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Selection matches disposition=awaiting_operator alone -- a genuine
        Rule-5 park (disposition=blocked) is excluded, but a stale terminal
        row (COMPLETED with a leftover awaiting_operator disposition) is
        still selected (Adopted Assumptions: disposition-only filter; the
        status gate is enforced downstream by requeue_ticket, not here)."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, select_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        held = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-held-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        genuine_blocked = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-held-2",
            disposition="blocked",
        )
        stale_terminal = _make_ticket_task(
            ticket_id="GEN-502",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            stage=Stage.PLAN,
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[held, genuine_blocked, stale_terminal]))

        selected = select_held_tickets("genhealth")

        assert {t.ticket_id for t in selected} == {"GEN-500", "GEN-502"}

    def test_lane_filter_restricts_selection(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """lane= restricts selection to the matching lane's held row only."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, select_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        lane_a = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-lane-a",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        lane_a.lane = "a"
        lane_b = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-lane-b",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        lane_b.lane = "b"
        save_dev_queue(DevQueueStore(tasks=[lane_a, lane_b]))

        selected = select_held_tickets("genhealth", lane="a")

        assert [t.ticket_id for t in selected] == ["GEN-500"]

    def test_empty_queue_returns_empty_list(self, tmp_config_dir: Path) -> None:
        from cw.dev_queue import select_held_tickets

        save_dev_queue(DevQueueStore(tasks=[]))

        assert select_held_tickets("genhealth") == []


class TestDrainHeldTickets:
    """Tests for drain_held_tickets()."""

    def test_drains_all_held_rows_for_client(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Two held rows both requeue to PENDING at their own current stage."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        first = _make_blocked_task(
            ticket_id="GEN-500",
            stage=Stage.PLAN,
            session_id="sess-drain-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        second = _make_blocked_task(
            ticket_id="GEN-501",
            stage=Stage.REVIEW,
            session_id="sess-drain-2",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[first, second]))

        outcomes = drain_held_tickets("genhealth")

        assert {o["ticket_id"] for o in outcomes} == {"GEN-500", "GEN-501"}
        assert all(o["status"] == "requeued" for o in outcomes)
        store = load_dev_queue()
        by_id = {t.ticket_id: t for t in store.tasks}
        assert by_id["GEN-500"].status == QueueItemStatus.PENDING
        assert by_id["GEN-500"].stage == Stage.PLAN
        assert by_id["GEN-500"].session_id is None
        assert by_id["GEN-501"].status == QueueItemStatus.PENDING
        assert by_id["GEN-501"].stage == Stage.REVIEW
        assert by_id["GEN-501"].session_id is None

    def test_mixed_held_and_blocked_queue_leaves_blocked_untouched(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A genuine disposition=blocked park is left BLOCKED_ON_USER
        untouched while the held row drains."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        held = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-mix-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        genuine_blocked = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-mix-2",
            disposition="blocked",
        )
        save_dev_queue(DevQueueStore(tasks=[held, genuine_blocked]))

        outcomes = drain_held_tickets("genhealth")

        assert [o["ticket_id"] for o in outcomes] == ["GEN-500"]
        store = load_dev_queue()
        by_id = {t.ticket_id: t for t in store.tasks}
        assert by_id["GEN-500"].status == QueueItemStatus.PENDING
        assert by_id["GEN-501"].status == QueueItemStatus.BLOCKED_ON_USER
        assert by_id["GEN-501"].disposition == "blocked"

    def test_empty_held_set_is_a_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """No held rows -> empty outcome list, queue snapshot unchanged."""
        from cw.dev_queue import drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        genuine_blocked = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-noop-1",
            disposition="blocked",
        )
        save_dev_queue(DevQueueStore(tasks=[genuine_blocked]))
        before = load_dev_queue()

        outcomes = drain_held_tickets("genhealth")

        assert outcomes == []
        after = load_dev_queue()
        assert after == before

    def test_partial_failure_continues_and_reports_both(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A RequeueStateError on one selected ticket does not abort the
        batch; the first ticket's mutation still persists and both outcomes
        are reported."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        first = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-fail-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        second = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-fail-2",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[first, second]))

        monkeypatch.setattr(
            "cw.dev_queue.drain.requeue_ticket", _requeue_that_fails_for("GEN-501")
        )

        outcomes = drain_held_tickets("genhealth")

        by_id = {o["ticket_id"]: o for o in outcomes}
        assert by_id["GEN-500"]["status"] == "requeued"
        assert by_id["GEN-501"]["status"] == "failed"
        assert "status raced away" in by_id["GEN-501"]["detail"]
        store = load_dev_queue()
        by_ticket = {t.ticket_id: t for t in store.tasks}
        assert by_ticket["GEN-500"].status == QueueItemStatus.PENDING
        assert by_ticket["GEN-501"].status == QueueItemStatus.BLOCKED_ON_USER

    def test_dry_run_reports_without_mutating(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """dry_run=True reports would_requeue and performs no mutation."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        held = _make_blocked_task(
            ticket_id="GEN-500",
            stage=Stage.IMPL,
            session_id="sess-dry-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[held]))

        outcomes = drain_held_tickets("genhealth", dry_run=True)

        assert len(outcomes) == 1
        assert outcomes[0]["status"] == "would_requeue"
        assert outcomes[0]["detail"] == "impl"
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_drain_excludes_a3_force_hold(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A row carrying #1160's A3 force-hold disposition is left untouched by
        both selection and drain (RFC 0011 A4 R11)."""
        from cw.dev_queue import (
            FINALIZE_GATE_HELD_DISPOSITION,
            drain_held_tickets,
            select_held_tickets,
        )

        assert FINALIZE_GATE_HELD_DISPOSITION == "finalize_gate_held"
        _write_client_yaml(tmp_config_dir, tmp_path)
        force_held = _make_blocked_task(
            ticket_id="GEN-500",
            stage=Stage.REVIEW,
            session_id="sess-force-1",
            disposition=FINALIZE_GATE_HELD_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[force_held]))

        assert select_held_tickets("genhealth") == []
        assert drain_held_tickets("genhealth") == []
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == "finalize_gate_held"

    def test_drain_includes_review_health_gate(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#1702: a review-health-gate park IS batch-releasable.

        Positive mirror of ``test_drain_excludes_a3_force_hold``: unlike a
        force hold (a deliberate operator stop), a degraded-review-health park
        clears by re-running review — exactly what drain does.
        """
        from cw.dev_queue import (
            REVIEW_HEALTH_GATE_DISPOSITION,
            drain_held_tickets,
            select_held_tickets,
        )

        assert REVIEW_HEALTH_GATE_DISPOSITION == "review_health_gate"
        _write_client_yaml(tmp_config_dir, tmp_path)
        health_gated = _make_blocked_task(
            ticket_id="GEN-502",
            stage=Stage.REVIEW,
            session_id="sess-health-1",
            disposition=REVIEW_HEALTH_GATE_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[health_gated]))

        assert [t.ticket_id for t in select_held_tickets("genhealth")] == ["GEN-502"]
        outcomes = drain_held_tickets("genhealth")

        assert [o["status"] for o in outcomes] == ["requeued"]
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-502")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_drain_includes_must_fix_mechanically_rejected(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#1714: a mechanically-rejected-MUST_FIX park IS batch-releasable.

        Same reasoning as ``test_drain_includes_review_health_gate`` above: the
        park says "review dropped a MUST_FIX before adjudicating it", which
        clears by re-running review — exactly what drain does. It is not a
        deliberate operator stop.
        """
        from cw.dev_queue import (
            REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION,
            drain_held_tickets,
            select_held_tickets,
        )

        assert (
            REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION
            == "codex_must_fix_mechanically_rejected"
        )
        _write_client_yaml(tmp_config_dir, tmp_path)
        parked = _make_blocked_task(
            ticket_id="GEN-503",
            stage=Stage.REVIEW,
            session_id="sess-mech-1",
            disposition=REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[parked]))

        assert [t.ticket_id for t in select_held_tickets("genhealth")] == ["GEN-503"]
        outcomes = drain_held_tickets("genhealth")

        assert [o["status"] for o in outcomes] == ["requeued"]
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-503")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_drain_includes_review_staleness_gate(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2123: a review-staleness park IS batch-releasable.

        Joins on the same terms as #1702/#1714 above, and deliberately NOT on
        ``BRANCH_STALENESS_GATE_DISPOSITION``'s (a documented non-member): a
        conflicting *branch* needs an operator merge before a re-run means anything,
        whereas stale review *artifacts* clear by re-running review -- exactly
        what drain does. A re-run that is itself still stale re-fires the gate.
        """
        from cw.dev_queue import (
            REVIEW_STALENESS_GATE_DISPOSITION,
            drain_held_tickets,
            select_held_tickets,
        )

        assert REVIEW_STALENESS_GATE_DISPOSITION == "review_artifacts_stale"
        _write_client_yaml(tmp_config_dir, tmp_path)
        parked = _make_blocked_task(
            ticket_id="GEN-504",
            stage=Stage.REVIEW,
            session_id="sess-stale-1",
            disposition=REVIEW_STALENESS_GATE_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[parked]))

        assert [t.ticket_id for t in select_held_tickets("genhealth")] == ["GEN-504"]
        outcomes = drain_held_tickets("genhealth")

        assert [o["status"] for o in outcomes] == ["requeued"]
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-504")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW

    def test_review_staleness_gate_disposition_membership(self) -> None:
        """#2123: in DRAIN_DISPOSITIONS, out of HOLD_DISPOSITIONS.

        HOLD_DISPOSITIONS membership would also make it eligible for
        concierge's false-park auto-requeue (same
        ``_REAP_ELIGIBLE_DISPOSITIONS_BASE`` lineage), which would spin a stale
        review straight back through the pipeline without a human seeing the
        signal and defeat the gate outright.
        """
        from cw.dev_queue import (
            DRAIN_DISPOSITIONS,
            HOLD_DISPOSITIONS,
            REVIEW_STALENESS_GATE_DISPOSITION,
        )

        assert REVIEW_STALENESS_GATE_DISPOSITION not in HOLD_DISPOSITIONS
        assert REVIEW_STALENESS_GATE_DISPOSITION in DRAIN_DISPOSITIONS

    def test_no_outer_lock_held_during_batch(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Regression guard for R4: two held rows, real (unmocked)
        requeue_ticket, must both complete without hanging -- proves
        drain_held_tickets holds no outer lock across the per-ticket calls
        (each of which takes dev_queue_lock() internally)."""
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        first = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-lock-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        second = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-lock-2",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[first, second]))

        outcomes = drain_held_tickets("genhealth")

        assert {o["ticket_id"] for o in outcomes} == {"GEN-500", "GEN-501"}
        assert all(o["status"] == "requeued" for o in outcomes)

    def test_drain_reports_skipped_live_session_for_blocked_ticket(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A live session for one held row yields a distinct
        skipped_live_session outcome, not "failed"; the sibling row still
        requeues (#2275)."""
        from cw.dev_queue import REVIEW_HEALTH_GATE_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        conflicting = _make_blocked_task(
            ticket_id="GEN-500",
            stage=Stage.REVIEW,
            session_id="sess-drain-dead",
            disposition=REVIEW_HEALTH_GATE_DISPOSITION,
        )
        sibling = _make_blocked_task(
            ticket_id="GEN-501",
            stage=Stage.REVIEW,
            session_id="sess-drain-sib",
            disposition=REVIEW_HEALTH_GATE_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[conflicting, sibling]))
        stray = _seed_live_ticket_session("GEN-500")
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)
        monkeypatch.setattr(
            "cw.dev_queue.requeue.core.get_native_daemon_client", lambda: fake
        )

        outcomes = drain_held_tickets("genhealth")

        by_id = {o["ticket_id"]: o for o in outcomes}
        skipped = by_id["GEN-500"]
        assert skipped["status"] == "skipped_live_session"
        assert stray.id in skipped["detail"]
        assert skipped["from_stage"] is None
        assert skipped["to_stage"] is None
        assert by_id["GEN-501"]["status"] == "requeued"
        store = {t.ticket_id: t for t in load_dev_queue().tasks}
        assert store["GEN-500"].status == QueueItemStatus.BLOCKED_ON_USER
        assert store["GEN-501"].status == QueueItemStatus.PENDING

    def test_drain_reports_skipped_roster_unreadable_with_reason(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unreadable roster cannot rule out a live session for ANY held
        row, so each is skipped with a distinct reason carried in the outcome
        -- neither "failed" nor "requeued" (#2275 review round 1)."""
        from cw.dev_queue import REVIEW_HEALTH_GATE_DISPOSITION, drain_held_tickets

        _write_client_yaml(tmp_config_dir, tmp_path)
        rows = [
            _make_blocked_task(
                ticket_id=ticket_id,
                stage=Stage.REVIEW,
                session_id=f"sess-{ticket_id}",
                disposition=REVIEW_HEALTH_GATE_DISPOSITION,
            )
            for ticket_id in ("GEN-500", "GEN-501")
        ]
        save_dev_queue(DevQueueStore(tasks=rows))
        fake = _fake_daemon_with_live()
        fake.roster_unreadable = True
        monkeypatch.setattr(
            "cw.dev_queue.requeue.core.get_native_daemon_client", lambda: fake
        )

        outcomes = drain_held_tickets("genhealth")

        assert [o["status"] for o in outcomes] == [
            "skipped_roster_unreadable",
            "skipped_roster_unreadable",
        ]
        for outcome in outcomes:
            _assert_roster_unreadable_refusal(
                outcome["detail"], fake.roster_path, outcome["ticket_id"]
            )
            assert outcome["from_stage"] is None
            assert outcome["to_stage"] is None
        assert all(
            t.status == QueueItemStatus.BLOCKED_ON_USER for t in load_dev_queue().tasks
        )


# ---------------------------------------------------------------------------
# TestUnblockTicket — unblock_ticket() mutation function
# ---------------------------------------------------------------------------


class TestUnblockTicket:
    """Tests for unblock_ticket()."""

    def test_unblock_park_marked_session(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """SALVAGE_PARKED session → last_result/reap_reason cleared, task PENDING."""
        from cw.config import load_state, save_state
        from cw.dev_queue import unblock_ticket
        from cw.models import CwState, ReapReason

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess8001")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess8001",
            last_result={"status": "salvage_parked"},
            reap_reason=ReapReason.SALVAGE_PARKED,
        )
        save_state(CwState(sessions=[session]))

        unblock_ticket("GEN-500", "genhealth")

        # Session mutations
        state = load_state()
        s = state.find_by_name_or_id("sess8001")
        assert s is not None
        assert s.last_result is None
        assert s.reap_reason is None

        # Queue mutations
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.session_id is None
        assert t.stage_base_ref is None

    def test_unblock_times_out_on_a_held_dev_queue_lock_and_writes_nothing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The inner dev-queue lock is bounded too (#2501): a clean retry."""
        from cw._flock import SESSIONS_LOCK_TIMEOUT_ENV
        from cw.config import dev_queue_file, dev_queue_lock, save_state, state_file
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import LockTimeoutError
        from cw.models import CwState, ReapReason
        from tests._shared.lock_helpers import _hold_flock

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess8004")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess8004",
                        last_result={"status": "salvage_parked"},
                        reap_reason=ReapReason.SALVAGE_PARKED,
                    )
                ]
            )
        )
        monkeypatch.setenv(SESSIONS_LOCK_TIMEOUT_ENV, "0.05")
        queue_path = dev_queue_file()
        queue_before = queue_path.read_bytes()
        sessions_before = state_file().read_bytes()

        with (
            _hold_flock(dev_queue_lock()),
            pytest.raises(LockTimeoutError) as exc_info,
        ):
            unblock_ticket("GEN-500", "genhealth")

        assert exc_info.value.lock_name == "dev_queue"
        assert queue_path.read_bytes() == queue_before
        assert state_file().read_bytes() == sessions_before

    def test_unblock_clears_escalation_fields(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """unblock_ticket clears escalation_parked_at/fired_at (#1015, Q5)."""
        from cw.config import save_state
        from cw.dev_queue import unblock_ticket
        from cw.models import CwState, ReapReason

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess8003")
        task.escalation_parked_at = datetime.now(UTC)
        task.escalation_fired_at = datetime.now(UTC)
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess8003",
            last_result={"status": "salvage_parked"},
            reap_reason=ReapReason.SALVAGE_PARKED,
        )
        save_state(CwState(sessions=[session]))

        unblock_ticket("GEN-500", "genhealth")

        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.escalation_parked_at is None
        assert t.escalation_fired_at is None

    def test_unblock_not_park_marked_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Session without SALVAGE_PARKED reap_reason raises UnblockStateError."""
        from cw.config import save_state
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess8002")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess8002",
            last_result=None,
            reap_reason=None,
        )
        save_state(CwState(sessions=[session]))

        with pytest.raises(UnblockStateError, match="not park-marked"):
            unblock_ticket("GEN-500", "genhealth")

    def test_unblock_missing_session_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """task.session_id not in sessions raises UnblockStateError."""
        from cw.config import save_state
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="no-such-session")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        with pytest.raises(UnblockStateError, match="session not found"):
            unblock_ticket("GEN-500", "genhealth")

    def test_unblock_non_blocked_task_raises(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """PENDING task raises UnblockStateError before checking sessions."""
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="GEN-500",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with pytest.raises(UnblockStateError, match="expected BLOCKED_ON_USER"):
            unblock_ticket("GEN-500", "genhealth")


# ---------------------------------------------------------------------------
# TestCLIApprove — cw dev-queue approve
# ---------------------------------------------------------------------------


class TestCLIApprove:
    """CLI tests for `cw dev-queue approve`."""

    @pytest.fixture(autouse=True)
    def _operator_machine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enter_operator_machine(monkeypatch, tmp_path)

    def test_approve_happy_path(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI approve advances stage and prints confirmation."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess7001")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess7001",
            last_result={"status": "plan_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "approve", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code == 0, result.output
        assert "plan -> impl" in result.output

    def test_approve_not_at_gate_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Ticket not at approval gate exits 1."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess7002")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess7002",
            last_result={"status": "ambiguities_pending_resolution"},
        )
        save_state(CwState(sessions=[session]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "approve", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code != 0

    def test_approve_cli_event_includes_plan_requeued_key(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """TICKET_APPROVED's event payload carries plan_requeued for both the
        unreviewed-requeue and reviewed-advance cases (#968)."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        events = capture_events(
            "cw.cli.dev_queue.approve", OrchestratorEventType.TICKET_APPROVED
        )
        runner = CliRunner()

        # Case 1: unreviewed plan -> plan_requeued=True, echoed re-queue message.
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-evt1")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-evt1",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        result = runner.invoke(
            main, ["dev-queue", "approve", "GEN-500", "--client", "genhealth"]
        )

        assert result.exit_code == 0, result.output
        assert len(events) == 1
        assert events[0][1]["plan_requeued"] is True
        assert (
            "Approved GEN-500 (genhealth): plan not yet quality-reviewed"
            " — re-queued at plan stage to run Plan Quality Review."
            " Re-run auto-dev-plan (or dispatch) to proceed."
        ) in result.output

        # Case 2: reviewed plan -> plan_requeued=False, ordinary advance message.
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task2 = _make_blocked_task(
            ticket_id="GEN-501", stage=Stage.PLAN, session_id="sess-evt2"
        )
        save_dev_queue(DevQueueStore(tasks=[task2]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess-evt2",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        result2 = runner.invoke(
            main, ["dev-queue", "approve", "GEN-501", "--client", "genhealth"]
        )

        assert result2.exit_code == 0, result2.output
        assert len(events) == 2
        assert events[1][1]["plan_requeued"] is False
        assert "plan -> impl" in result2.output

    def test_approve_cli_echoes_promotion_note(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A promoted draft is reported on the advance line (#2342)."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess7101")
        cw_dir = _seed_plan_worktree(
            task,
            tmp_path / "wt-cli-promote",
            plan=plan_body(),
            draft=_RECONCILED_DRAFT_BODY,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess7101",
                        last_result={
                            "status": "plan_pending_approval",
                            "plan_draft_fingerprint": _RECONCILED_DRAFT_FINGERPRINT,
                        },
                    )
                ]
            )
        )

        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "GEN-500", "--client", "genhealth"]
        )

        assert result.exit_code == 0, result.output
        assert "plan -> impl" in result.output
        assert "promoted the approved .cw/plan-draft.md to .cw/plan.md" in result.output
        assert (cw_dir / "plan.md").read_text(
            encoding="utf-8"
        ) == _RECONCILED_DRAFT_BODY

    def test_approve_cli_promotion_failure_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unreadable draft fails the CLI approve and names the worktree."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess7102")
        worktree = tmp_path / "wt-cli-fail"
        cw_dir = _seed_plan_worktree(task, worktree, plan=plan_body())
        (cw_dir / "plan-draft.md").mkdir()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        session_id="sess7102",
                        last_result={"status": "plan_pending_approval"},
                    )
                ]
            )
        )

        result = CliRunner().invoke(
            main, ["dev-queue", "approve", "GEN-500", "--client", "genhealth"]
        )

        assert result.exit_code != 0
        assert str(worktree) in result.output


# ---------------------------------------------------------------------------
# TestCLIRequeue — cw dev-queue requeue
# ---------------------------------------------------------------------------


class TestCLIRequeue:
    """CLI tests for `cw dev-queue requeue`."""

    def test_requeue_same_stage(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """Requeue without --stage re-runs current stage."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess6001")
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code == 0, result.output
        assert "impl -> impl" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_releases_a_pre_upgrade_engine_park(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A row parked review_engine_modified before the park was removed.

        It still carries the old ``review_engine_allows`` list. A plain requeue
        releases it to PENDING at REVIEW, and the save drops the old key.
        """
        from cw.config import dev_queue_file

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess-eng",
            disposition="review_engine_modified",
            blocked_reason="review_engine_modified",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        path = dev_queue_file()
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["tasks"][0]["review_engine_allows"] = [
            {
                "head_sha": "a" * 40,
                "actor": "octocat",
                "reason": "reviewed",
                "recorded_at": "2026-01-01T00:00:00Z",
            }
        ]
        path.write_text(json.dumps(raw), encoding="utf-8")

        result = CliRunner().invoke(
            main, ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"]
        )

        assert result.exit_code == 0, result.output
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.stage == Stage.REVIEW
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert "review_engine_allows" not in saved["tasks"][0]

    def test_requeue_with_forward_stage(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--stage impl from plan advances forward."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        # No worktree exists in this test; stub the tracker fallback the
        # #1681 impl-bypass guard falls through to.
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess6002")
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--stage",
                "impl",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "plan -> impl" in result.output

    def test_requeue_backward_stage_infers_regress(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2692: a backward --stage on a parked row is an inferred regress."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess6003")
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--stage",
                "plan",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Inferred --regress: 'plan' is behind 'review'." in result.stdout
        assert "Requeued GEN-500 (genhealth): review -> plan (PENDING)" in (
            result.stdout
        )
        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.PENDING
        assert row.stage == Stage.PLAN
        assert row.regress_attempts == 1

    def test_requeue_live_session_exits_nonzero(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A live session for the ticket refuses the CLI requeue (#2275).

        The CLI resolves its one daemon client (#2517) and passes it to
        ``requeue_ticket``; the ``native_daemon=None`` default branch is
        exercised by the ``drain`` tests.
        """
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-dead-cli")
        save_dev_queue(DevQueueStore(tasks=[task]))
        stray = _seed_live_ticket_session()
        fake = _fake_daemon_with_live(_LIVE_SURFACE_REF)
        # #2517: the CLI resolves the one client and hands it to requeue_ticket.
        monkeypatch.setattr(
            "cw.cli.dev_queue.crud.get_native_daemon_client", lambda: fake
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )

        assert result.exit_code != 0
        assert stray.id in result.output
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_requeue_unreadable_roster_exits_nonzero(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An unreadable roster refuses the CLI requeue with the distinct
        fail-closed message (#2275 review round 1)."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-dead-cli")
        save_dev_queue(DevQueueStore(tasks=[task]))
        fake = _fake_daemon_with_live()
        fake.roster_unreadable = True
        monkeypatch.setattr(
            "cw.cli.dev_queue.crud.get_native_daemon_client", lambda: fake
        )

        result = CliRunner().invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )

        assert result.exit_code != 0
        _assert_roster_unreadable_refusal(
            " ".join(result.output.split()), fake.roster_path
        )
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_requeue_impl_bypass_without_plan_exits_nonzero(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--stage impl with neither a local nor tracker plan exits nonzero
        and surfaces the refusal message via @handle_errors (#1681)."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        missing_wt = tmp_path / "no-such-worktree"
        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.worktree_path_for",
            lambda _client, _branch: missing_wt,
        )
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-cli-bypass")
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--stage",
                "impl",
            ],
        )
        assert result.exit_code != 0
        assert ".cw/plan.md" in result.output

    def test_requeue_pending_row_is_an_idempotent_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#2692: requeue of a PENDING ticket is a no-op that exits 0."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = TicketTask(
            ticket_id="GEN-500",
            client="genhealth",
            status=QueueItemStatus.PENDING,
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        before = load_dev_queue().model_dump()

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code == 0, result.output
        assert "is already PENDING at plan; nothing to requeue." in result.stdout
        from cw.events import read_events

        assert read_events(event_types=[OrchestratorEventType.TICKET_REQUEUED]) == []
        assert load_dev_queue().model_dump() == before

    # -- Issue #917: --regress flag ----------------------------------------

    def test_requeue_regress_backward_allowed(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """`--regress --stage impl` from review succeeds and moves backward."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess6101")
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--regress",
                "--stage",
                "impl",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "review -> impl" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.stage == Stage.IMPL
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_regress_refused_on_running(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """`--regress` on a RUNNING task exits nonzero."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id="sess6102",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--regress",
                "--stage",
                "impl",
            ],
        )
        assert result.exit_code != 0

    def test_requeue_regress_without_stage_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """`--regress` without `--stage` exits nonzero."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess6103")
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--regress",
            ],
        )
        assert result.exit_code != 0

    def test_requeue_regress_emits_regress_provenance_event(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--regress` emits TICKET_REQUEUED with cli_regress provenance."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess6104")
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--regress",
                "--stage",
                "impl",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_regress"
        assert payload["regressed"] is True
        assert payload["regress_attempts"] == 1

    def test_requeue_ordinary_event_has_no_regress_fields(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Plain forward requeue omits the regress_attempts key entirely."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        # No worktree exists in this test; stub the tracker fallback the
        # #1681 impl-bypass guard falls through to.
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
        )
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess6105")
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--stage",
                "impl",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue"
        assert payload["regressed"] is False
        assert "regress_attempts" not in payload

    # -- Issue #1018: --from-cancelled requeue escape hatch -----------------

    def test_requeue_from_cancelled_cli_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """`--from-cancelled` on a CANCELLED ticket exits 0 and moves PENDING."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6201",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-cancelled",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "impl -> impl" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_from_cancelled_cli_without_flag_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """CANCELLED ticket without --from-cancelled exits 1 and names the
        escape hatch in the printed error."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6202",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code != 0
        assert "--from-cancelled" in result.output

    def test_requeue_from_cancelled_emits_reason_event(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--from-cancelled` emits TICKET_REQUEUED with the
        cli_requeue_from_cancelled provenance reason."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6203",
            status=QueueItemStatus.CANCELLED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-cancelled",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue_from_cancelled"
        assert payload["regressed"] is False

    def test_requeue_from_cancelled_flag_on_approvable_row_emits_plain_reason(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--from-cancelled` passed defensively on an already-approvable
        (BLOCKED_ON_USER) row must NOT emit the cli_requeue_from_cancelled
        reason — that would falsely claim the row was recovered from
        CANCELLED when the CANCELLED branch never fired."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6204",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-cancelled",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue"

    def test_requeue_from_failed_cli_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """`--from-failed` on a FAILED ticket exits 0 and moves PENDING."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6301",
            status=QueueItemStatus.FAILED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-failed",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "impl -> impl" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_from_failed_cli_without_flag_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """FAILED ticket without --from-failed exits nonzero and names the
        escape hatch in the printed error."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6302",
            status=QueueItemStatus.FAILED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code != 0
        assert "--from-failed" in result.output

    def test_requeue_from_failed_emits_reason_event(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--from-failed` emits TICKET_REQUEUED with the
        cli_requeue_from_failed provenance reason."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6303",
            status=QueueItemStatus.FAILED,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-failed",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue_from_failed"
        assert payload["regressed"] is False

    def test_requeue_from_failed_flag_on_approvable_row_emits_plain_reason(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--from-failed` passed defensively on an already-approvable
        (BLOCKED_ON_USER) row must NOT emit the cli_requeue_from_failed
        reason — that would falsely claim the row was recovered from FAILED
        when the FAILED branch never fired."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6304",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-failed",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue"

    # -- GitHub #2023: --from-completed requeue escape hatch ----------------

    def test_requeue_from_completed_cli_succeeds(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """`--from-completed` on a COMPLETED ticket exits 0 and moves PENDING."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id="sess6401",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-completed",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "finalize -> finalize" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_requeue_from_completed_cli_without_flag_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """COMPLETED ticket without --from-completed exits nonzero and names
        the escape hatch in the printed error."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id="sess6402",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "requeue", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code != 0
        assert "--from-completed" in result.output

    def test_requeue_from_completed_emits_reason_event(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--from-completed` emits TICKET_REQUEUED with the
        cli_requeue_from_completed provenance reason."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.FINALIZE,
            session_id="sess6403",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-completed",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue_from_completed"
        assert payload["regressed"] is False

    def test_requeue_from_completed_flag_on_approvable_row_emits_plain_reason(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`--from-completed` passed defensively on an already-approvable
        (BLOCKED_ON_USER) row must NOT emit the cli_requeue_from_completed
        reason — that would falsely claim the row was recovered from
        COMPLETED when the COMPLETED branch never fired."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.IMPL,
            session_id="sess6404",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        captured: list[dict[str, object]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue._requeue_echo.record_event",
            lambda _type, payload=None, **__: captured.append(payload or {}),
        )

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "requeue",
                "GEN-500",
                "--client",
                "genhealth",
                "--from-completed",
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(captured) == 1
        payload = captured[0]
        assert payload["reason"] == "cli_requeue"


# ---------------------------------------------------------------------------
# #2517 — approve / requeue close an orphaned routed-result session
# ---------------------------------------------------------------------------

_ORPHAN_ID = "sess-orphan"


class _OrphanWorld(NamedTuple):
    fake: FakeNativeDaemonClient
    surface: str
    worktree: Path
    client_cfg: ClientConfig
    task: TicketTask


def _seed_cli_orphan(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stage: Stage = Stage.PLAN,
    last_status: str | None = "plan_pending_approval",
    row_status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    blocked_reason: str | None = None,
    row_session_id: str = _ORPHAN_ID,
) -> _OrphanWorld:
    """A parked GEN-500 row bound to a live marker orphan homed on its worktree.

    The worker is seeded with ``seed_live_worker(worktree)`` (R7), so the
    occupancy screen reads a genuinely live home, not an unreadable roster.
    Both CLI daemon seams are patched to the same fake, and the stop
    confirmation reads the roster exactly once.
    """
    from cw.config import get_client
    from cw.native_daemon import FakeNativeDaemonClient

    _write_client_yaml(tmp_config_dir, tmp_path)
    client_cfg = get_client("genhealth")
    worktree = worktree_path_for(
        client_cfg, f"{client_cfg.feature_branch_prefix}/GEN-500"
    )
    worktree.mkdir(parents=True, exist_ok=True)
    fake = FakeNativeDaemonClient()
    surface = fake.seed_live_worker(worktree)
    extra = {"status": last_status} if last_status is not None else {}
    _seed_live_ticket_session(
        session_id=_ORPHAN_ID,
        surface_ref=surface,
        last_result=_routed_last_result(**extra),
        worktree_path=worktree,
    )
    task = _make_blocked_task(
        stage=stage,
        status=row_status,
        session_id=row_session_id,
        blocked_reason=blocked_reason,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    orphan_close = "cw.cli.routed_orphan_close"
    monkeypatch.setattr(f"{orphan_close}.get_native_daemon_client", lambda: fake)
    monkeypatch.setattr("cw.cli.dev_queue.crud.get_native_daemon_client", lambda: fake)
    monkeypatch.setattr(f"{orphan_close}._ROUTED_STOP_CONFIRM_TIMEOUT_SECS", 0.0)
    monkeypatch.setattr(f"{orphan_close}._ROUTED_STOP_CONFIRM_INTERVAL_SECS", 0.0)
    return _OrphanWorld(fake, surface, worktree, client_cfg, task)


def _orphan_status() -> SessionStatus:
    from cw.config import load_state

    return next(s for s in load_state().sessions if s.id == _ORPHAN_ID).status


def _gen500() -> TicketTask:
    return next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")


def _invoke(*args: str) -> Result:
    return CliRunner().invoke(
        main, ["dev-queue", *args, "GEN-500", "--client", "genhealth"]
    )


def _stop_never_takes(
    monkeypatch: pytest.MonkeyPatch, fake: FakeNativeDaemonClient, shape: str
) -> None:
    if shape == "worker_still_listed":
        _stop_leaves_worker_listed(monkeypatch, fake)
    else:
        _stop_makes_roster_unreadable(monkeypatch, fake)


_STOP_FAILURE_SHAPES = pytest.mark.parametrize(
    "shape", ["worker_still_listed", "roster_unreadable_after_stop"]
)


class TestCLIApproveRoutedOrphan:
    """`cw dev-queue approve` closes the orphan AFTER the transition (#2517)."""

    @pytest.fixture(autouse=True)
    def _operator_machine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _enter_operator_machine(monkeypatch, tmp_path)

    def test_acceptance_approve_frees_the_worktree_for_the_next_tick(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _seed_cli_orphan(tmp_config_dir, tmp_path, monkeypatch)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        pending_copy = world.task.model_copy(update={"status": QueueItemStatus.PENDING})
        reason = resolve_occupied_ticket_ids(
            world.client_cfg, DevQueueStore(tasks=[pending_copy]), daemon=world.fake
        )["GEN-500"]
        assert is_genuinely_live_home_reason(reason)
        assert "unreadable" not in reason

        result = _invoke("approve")

        assert result.exit_code == 0, result.output
        assert _gen500().status == QueueItemStatus.PENDING
        assert _orphan_status() == SessionStatus.COMPLETED
        assert world.fake.stop_calls == [world.surface]
        approved_at = result.output.index("Approved GEN-500 (genhealth)")
        closed_at = result.output.index(
            f"Closed orphaned routed-result session {_ORPHAN_ID} for GEN-500"
        )
        assert approved_at < closed_at
        assert "GEN-500" not in resolve_occupied_ticket_ids(
            world.client_cfg, load_dev_queue(), daemon=world.fake
        )

    @_STOP_FAILURE_SHAPES
    def test_unconfirmed_stop_exits_nonzero_after_the_approval(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        shape: str,
    ) -> None:
        world = _seed_cli_orphan(tmp_config_dir, tmp_path, monkeypatch)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        approved = capture_events(
            "cw.cli.dev_queue.approve", OrchestratorEventType.TICKET_APPROVED
        )
        _stop_never_takes(monkeypatch, world.fake, shape)

        result = _invoke("approve")

        assert result.exit_code != 0
        output = " ".join(result.output.split())
        assert _ORPHAN_ID in output
        assert f"claude stop {world.surface}" in output
        assert str(world.fake.roster_path) in output
        assert "Approved GEN-500 (genhealth), but routed-result session" in output
        assert "row is released" in output
        assert "Do NOT re-run approve" in output
        assert close_command(_ORPHAN_ID) in output
        assert _gen500().status == QueueItemStatus.PENDING
        assert _orphan_status() == SessionStatus.ACTIVE
        assert len(approved) == 1

        retry = _invoke("approve")

        assert retry.exit_code != 0
        assert world.fake.stop_calls == [world.surface]

    def test_draining_orphan_is_left_running(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _seed_cli_orphan(tmp_config_dir, tmp_path, monkeypatch)
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _write_agent_spawn_stamp(
            world.worktree,
            unresolved_count=1,
            stamped_at=datetime.now(UTC) - timedelta(minutes=5),
        )

        result = _invoke("approve")

        assert result.exit_code == 0, result.output
        assert "Left running" in result.output
        assert "background work is still draining" in " ".join(result.output.split())
        assert world.fake.stop_calls == []
        assert _gen500().status == QueueItemStatus.PENDING
        assert _orphan_status() == SessionStatus.ACTIVE

    def test_review_signoff_park_pins_then_second_approve_closes(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = _seed_cli_orphan(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            stage=Stage.REVIEW,
            last_status="review_pending_approval",
        )
        task = _gen500()
        task.signoff = "operator"
        save_dev_queue(DevQueueStore(tasks=[task]))

        parked = _invoke("approve")

        assert parked.exit_code == 0, parked.output
        assert _gen500().status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert _gen500().session_id == _ORPHAN_ID
        assert _orphan_status() == SessionStatus.ACTIVE
        assert world.fake.stop_calls == []
        assert "pinned by GEN-500 (genhealth, AWAITING_OPERATOR_SIGNOFF)" in (
            parked.output
        )
        assert close_command(_ORPHAN_ID) in parked.output

        cleared = _invoke("approve")

        assert cleared.exit_code == 0, cleared.output
        assert _gen500().status != QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert _orphan_status() == SessionStatus.COMPLETED
        assert world.fake.stop_calls == [world.surface]

    def test_orphan_pinned_by_another_tickets_row_is_left_alone(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.config import load_state, save_state

        world = _seed_cli_orphan(
            tmp_config_dir, tmp_path, monkeypatch, row_session_id="sess-gate"
        )
        state = load_state()
        state.sessions.append(
            _make_session(
                session_id="sess-gate",
                last_result={"status": "plan_pending_approval"},
            )
        )
        save_state(state)
        other = _make_blocked_task(
            ticket_id="GEN-501",
            status=QueueItemStatus.RUNNING,
            session_id=_ORPHAN_ID,
        )
        save_dev_queue(DevQueueStore(tasks=[world.task, other]))
        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )

        result = _invoke("approve")

        assert result.exit_code == 0, result.output
        assert "pinned by GEN-501 (genhealth, RUNNING)" in result.output
        assert world.fake.stop_calls == []
        assert _orphan_status() == SessionStatus.ACTIVE

    def test_refused_approve_stops_nothing(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nothing irreversible precedes the transition (R2)."""
        world = _seed_cli_orphan(
            tmp_config_dir, tmp_path, monkeypatch, last_status=None
        )

        result = _invoke("approve")

        assert result.exit_code != 0
        assert _gen500().status == QueueItemStatus.BLOCKED_ON_USER
        assert world.fake.stop_calls == []
        assert _orphan_status() == SessionStatus.ACTIVE

    def _stub_scope_drift_head(
        self,
        monkeypatch: pytest.MonkeyPatch,
        head: tuple[str | None, bool] = (_APPROVED_HEAD, True),
    ) -> None:
        def _fake_head(
            branch: str, *, timeout: int = 10, cwd: Path | None = None
        ) -> tuple[str | None, bool]:
            del branch, timeout, cwd
            return head

        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.branch_head_sha_on_origin", _fake_head
        )
        monkeypatch.setattr(
            "cw.operator_identity.cached_gh_login", lambda: "test-operator"
        )

    def _seed_scope_drift(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> _OrphanWorld:
        world = _seed_cli_orphan(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            stage=Stage.IMPL,
            last_status=None,
            blocked_reason="plan_scope_drift",
        )
        task = _gen500()
        task.stage_base_ref = "base0000"
        save_dev_queue(DevQueueStore(tasks=[task]))
        return world

    def test_scope_drift_approve_closes_after_the_grant(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        self._stub_scope_drift_head(monkeypatch)

        result = _invoke("approve", "--scope-drift", "src/a.py")

        assert result.exit_code == 0, result.output
        assert _gen500().status == QueueItemStatus.PENDING
        assert _gen500().stage == Stage.IMPL
        assert _orphan_status() == SessionStatus.COMPLETED
        assert world.fake.stop_calls == [world.surface]
        assert result.output.index("Approved scope drift") < result.output.index(
            f"Closed orphaned routed-result session {_ORPHAN_ID}"
        )

    def test_scope_drift_unconfirmed_stop_keeps_the_grant(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        self._stub_scope_drift_head(monkeypatch)
        _stop_leaves_worker_listed(monkeypatch, world.fake)

        result = _invoke("approve", "--scope-drift", "src/a.py")

        assert result.exit_code != 0
        assert _gen500().status == QueueItemStatus.PENDING
        assert _gen500().scope_drift_approved_extra_files == ["src/a.py"]
        assert _orphan_status() == SessionStatus.ACTIVE

    def test_refused_scope_drift_stops_nothing(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._seed_scope_drift(tmp_config_dir, tmp_path, monkeypatch)
        self._stub_scope_drift_head(monkeypatch, head=(None, False))

        result = _invoke("approve", "--scope-drift", "src/a.py")

        assert result.exit_code != 0
        assert world.fake.stop_calls == []
        assert _orphan_status() == SessionStatus.ACTIVE


class TestCLIRequeueRoutedOrphan:
    """`cw dev-queue requeue` closes the orphan BEFORE requeue_ticket (#2517)."""

    def _seed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        row_status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    ) -> _OrphanWorld:
        return _seed_cli_orphan(
            tmp_config_dir,
            tmp_path,
            monkeypatch,
            stage=Stage.IMPL,
            last_status=None,
            row_status=row_status,
        )

    def test_requeue_closes_the_orphan_then_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch)

        result = _invoke("requeue")

        assert result.exit_code == 0, result.output
        assert _orphan_status() == SessionStatus.COMPLETED
        assert world.fake.stop_calls == [world.surface]
        assert _gen500().status == QueueItemStatus.PENDING
        closed_at = result.output.index(
            f"Closed orphaned routed-result session {_ORPHAN_ID}"
        )
        assert closed_at < result.output.index("Requeued GEN-500")

    def test_inferred_regress_closes_the_orphan_then_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2692: a backward --stage without --regress is inferred, so the
        orphan close runs like any other legal requeue."""
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch)

        result = _invoke("requeue", "--stage", "plan")

        assert result.exit_code == 0, result.output
        assert world.fake.stop_calls == [world.surface]
        assert _orphan_status() == SessionStatus.COMPLETED
        assert _gen500().status == QueueItemStatus.PENDING
        assert _gen500().stage == Stage.PLAN

    @_STOP_FAILURE_SHAPES
    def test_unconfirmed_stop_refuses_and_leaves_the_row(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        shape: str,
    ) -> None:
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        _stop_never_takes(monkeypatch, world.fake, shape)
        before = load_dev_queue().model_dump()

        result = _invoke("requeue")

        assert result.exit_code != 0
        output = " ".join(result.output.split())
        assert "The row was not requeued." in output
        assert "status flip alone" in output
        assert load_dev_queue().model_dump() == before
        assert _orphan_status() == SessionStatus.ACTIVE

    def test_draining_orphan_refuses_without_a_stop(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        _write_agent_spawn_stamp(
            world.worktree,
            unresolved_count=1,
            stamped_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        before = load_dev_queue().model_dump()

        result = _invoke("requeue")

        assert result.exit_code != 0
        assert "background work is still draining" in " ".join(result.output.split())
        assert world.fake.stop_calls == []
        assert load_dev_queue().model_dump() == before

    def test_second_live_session_is_predicted_and_nothing_is_stopped(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch)
        second = world.fake.seed_live_worker(tmp_path / "wt-second")
        _seed_live_ticket_session(session_id="sess-second", surface_ref=second)

        result = _invoke("requeue")

        assert result.exit_code != 0
        assert "sess-second" in result.output
        assert world.fake.stop_calls == []
        assert _orphan_status() == SessionStatus.ACTIVE
        assert _gen500().status == QueueItemStatus.BLOCKED_ON_USER

    @pytest.mark.parametrize(
        ("row_status", "args"),
        [(QueueItemStatus.BLOCKED_ON_USER, ("--regress",))],
        ids=["regress_without_stage"],
    )
    def test_predicted_refusals_stop_nothing(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        row_status: QueueItemStatus,
        args: tuple[str, ...],
    ) -> None:
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch, row_status=row_status)

        result = _invoke("requeue", *args)

        assert result.exit_code != 0
        assert world.fake.stop_calls == []
        assert _orphan_status() == SessionStatus.ACTIVE

    def test_pending_row_noop_stops_nothing(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2692: the idempotent no-op exits before the routed-orphan close."""
        world = self._seed(
            tmp_config_dir, tmp_path, monkeypatch, row_status=QueueItemStatus.PENDING
        )

        result = _invoke("requeue")

        assert result.exit_code == 0, result.output
        assert "already PENDING" in result.output
        assert world.fake.stop_calls == []
        assert _orphan_status() == SessionStatus.ACTIVE

    def test_lock_timeout_after_the_close_is_the_accepted_residual(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.exceptions import LockTimeoutError

        self._seed(tmp_config_dir, tmp_path, monkeypatch)

        def _timeout(*_args: object, **_kwargs: object) -> dict[str, object]:
            msg = "dev-queue lock timed out"
            raise LockTimeoutError(
                msg, lock_name="dev_queue", lock_path=tmp_path / "x.lock", waited_s=1.0
            )

        monkeypatch.setattr("cw.cli.dev_queue.crud.requeue_ticket", _timeout)

        result = _invoke("requeue")

        assert result.exit_code != 0
        assert f"Closed orphaned routed-result session {_ORPHAN_ID}" in result.output
        assert _orphan_status() == SessionStatus.COMPLETED
        assert _gen500().status == QueueItemStatus.BLOCKED_ON_USER

    @pytest.mark.parametrize(
        ("row_status", "args"),
        [
            (QueueItemStatus.CANCELLED, ("--from-cancelled",)),
            (QueueItemStatus.BLOCKED_ON_USER, ("--stage", "plan", "--regress")),
        ],
        ids=["from_cancelled", "regress"],
    )
    def test_requeue_variants_also_close(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        row_status: QueueItemStatus,
        args: tuple[str, ...],
    ) -> None:
        world = self._seed(tmp_config_dir, tmp_path, monkeypatch, row_status=row_status)

        result = _invoke("requeue", *args)

        assert result.exit_code == 0, result.output
        assert f"Closed orphaned routed-result session {_ORPHAN_ID}" in result.output
        assert world.fake.stop_calls == [world.surface]
        assert _orphan_status() == SessionStatus.COMPLETED


# ---------------------------------------------------------------------------
# TestCLIDevQueueDrain — cw dev-queue drain --held (RFC 0011 A4, #1161)
# ---------------------------------------------------------------------------


class TestCLIDevQueueDrain:
    """CLI tests for `cw dev-queue drain --held`."""

    def test_drain_held_requeues_matching_rows(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-cli-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "drain", "--held", "--client", "genhealth"],
        )

        assert result.exit_code == 0, result.output
        assert "GEN-500" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING

    def test_drain_missing_client_is_usage_error(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-cli-2",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "drain", "--held"])

        assert result.exit_code != 0
        assert "Missing option" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_drain_missing_held_flag_is_usage_error(self, tmp_config_dir: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(main, ["dev-queue", "drain", "--client", "genhealth"])

        assert result.exit_code != 0
        assert "Missing option" in result.output

    def test_drain_empty_selection_exits_zero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _write_client_yaml(tmp_config_dir, tmp_path)
        save_dev_queue(DevQueueStore(tasks=[]))

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "drain", "--held", "--client", "genhealth"]
        )

        assert result.exit_code == 0, result.output
        assert "No held tickets to drain" in result.output

    @pytest.mark.parametrize("flags", [(), ("--dry-run",)], ids=["drain", "dry-run"])
    def test_drain_never_releases_a_stage_stop(
        self, tmp_config_dir: Path, tmp_path: Path, flags: tuple[str, ...]
    ) -> None:
        """#4420: a stop is released one ticket at a time, never in a batch."""
        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(disposition=STAGE_STOP_HELD_DISPOSITION)
        save_dev_queue(DevQueueStore(tasks=[task]))
        before = load_dev_queue()

        result = CliRunner().invoke(
            main, ["dev-queue", "drain", "--held", "--client", "genhealth", *flags]
        )

        assert result.exit_code == 0, result.output
        assert "No held tickets to drain for genhealth." in result.output
        assert load_dev_queue() == before

    def test_drain_lane_filter(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        _write_client_yaml(tmp_config_dir, tmp_path)
        lane_a = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-cli-lane-a",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        lane_a.lane = "a"
        lane_b = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-cli-lane-b",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        lane_b.lane = "b"
        save_dev_queue(DevQueueStore(tasks=[lane_a, lane_b]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "drain",
                "--held",
                "--client",
                "genhealth",
                "--lane",
                "a",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "GEN-500" in result.output
        assert "GEN-501" not in result.output
        store = load_dev_queue()
        by_id = {t.ticket_id: t for t in store.tasks}
        assert by_id["GEN-500"].status == QueueItemStatus.PENDING
        assert by_id["GEN-501"].status == QueueItemStatus.BLOCKED_ON_USER

    def test_drain_dry_run_no_mutation(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-cli-dry-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            [
                "dev-queue",
                "drain",
                "--held",
                "--client",
                "genhealth",
                "--dry-run",
            ],
        )

        assert result.exit_code == 0, result.output
        assert "Would drain" in result.output
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_drain_partial_failure_nonzero_exit(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        _write_client_yaml(tmp_config_dir, tmp_path)
        first = _make_blocked_task(
            ticket_id="GEN-500",
            session_id="sess-cli-fail-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        second = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-cli-fail-2",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[first, second]))

        monkeypatch.setattr(
            "cw.dev_queue.drain.requeue_ticket", _requeue_that_fails_for("GEN-501")
        )

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "drain", "--held", "--client", "genhealth"]
        )

        assert result.exit_code != 0
        assert "Drained GEN-500" in result.output
        assert "Failed to drain GEN-501" in result.output

    def test_drain_events_emitted_per_success(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        _write_client_yaml(tmp_config_dir, tmp_path)
        first = _make_blocked_task(
            ticket_id="GEN-500",
            stage=Stage.PLAN,
            session_id="sess-cli-evt-1",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        second = _make_blocked_task(
            ticket_id="GEN-501",
            session_id="sess-cli-evt-2",
            disposition=AWAITING_OPERATOR_DISPOSITION,
        )
        save_dev_queue(DevQueueStore(tasks=[first, second]))

        monkeypatch.setattr(
            "cw.dev_queue.drain.requeue_ticket", _requeue_that_fails_for("GEN-501")
        )
        events: list[tuple[OrchestratorEventType, dict[str, object], str | None]] = []
        monkeypatch.setattr(
            "cw.cli.dev_queue.crud.record_event",
            lambda etype, payload=None, **kw: events.append(
                (etype, payload or {}, kw.get("correlation_id"))
            ),
        )

        runner = CliRunner()
        result = runner.invoke(
            main, ["dev-queue", "drain", "--held", "--client", "genhealth"]
        )

        assert result.exit_code != 0
        requeued_events = [
            e for e in events if e[0] == OrchestratorEventType.TICKET_REQUEUED
        ]
        assert len(requeued_events) == 1
        _, payload, _ = requeued_events[0]
        assert payload["ticket_id"] == "GEN-500"
        assert payload["reason"] == "cli_drain_held"
        assert payload["from_stage"] == "plan"
        assert payload["to_stage"] == "plan"


# ---------------------------------------------------------------------------
# TestCLIUnblock — cw dev-queue unblock
# ---------------------------------------------------------------------------


class TestCLIUnblock:
    """CLI tests for `cw dev-queue unblock`."""

    def test_unblock_happy_path(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        """CLI unblock clears park markers and prints confirmation."""
        from cw.config import save_state
        from cw.models import CwState, ReapReason

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess5001")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess5001",
            last_result={"status": "salvage_parked"},
            reap_reason=ReapReason.SALVAGE_PARKED,
        )
        save_state(CwState(sessions=[session]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "unblock", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code == 0, result.output
        assert "Unblocked GEN-500" in result.output

    def test_unblock_not_park_marked_exits_nonzero(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Non-park-marked session exits 1."""
        from cw.config import save_state
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.IMPL, session_id="sess5002")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(session_id="sess5002", reap_reason=None)
        save_state(CwState(sessions=[session]))

        runner = CliRunner()
        result = runner.invoke(
            main,
            ["dev-queue", "unblock", "GEN-500", "--client", "genhealth"],
        )
        assert result.exit_code != 0


# ---------------------------------------------------------------------------
# TestTransitionTaskStatus
# ---------------------------------------------------------------------------


class TestTransitionTaskStatus:
    def test_sets_status(self) -> None:
        """transition_task_status mutates the task's status field in place."""
        task = TicketTask(
            ticket_id="T-1", client="genhealth", status=QueueItemStatus.PENDING
        )
        transition_task_status(task, QueueItemStatus.COMPLETED)
        assert task.status == QueueItemStatus.COMPLETED

    def test_all_valid_statuses(self) -> None:
        """transition_task_status accepts every QueueItemStatus value."""
        for status in QueueItemStatus:
            task = TicketTask(
                ticket_id="T-2", client="genhealth", status=QueueItemStatus.PENDING
            )
            transition_task_status(task, status)
            assert task.status == status

    def test_cancel_task_for_session_routes_through_seam(
        self, tmp_dev_queue: Path
    ) -> None:
        """cancel_task_for_session calls transition_task_status for the status write."""
        from unittest.mock import patch

        task = TicketTask(
            ticket_id="GEN-1",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            session_id="sess-seam-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        with patch(
            "cw.dev_queue.crud.transition_task_status", wraps=transition_task_status
        ) as spy:
            result = cancel_task_for_session("sess-seam-1")

        assert result is True
        assert spy.called
        new_status = spy.call_args.args[1]
        assert new_status == QueueItemStatus.CANCELLED
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.CANCELLED

    def test_terminal_stamps_disposition_and_completed_at(self) -> None:
        """COMPLETED/BLOCKED_ON_USER/FAILED stamp disposition + completed_at."""
        for status in (
            QueueItemStatus.COMPLETED,
            QueueItemStatus.BLOCKED_ON_USER,
            QueueItemStatus.FAILED,
        ):
            task = TicketTask(
                ticket_id="T-dsp", client="genhealth", status=QueueItemStatus.PENDING
            )
            before = datetime.now(UTC)
            transition_task_status(
                task, status, disposition="shipped", pr_url="http://x"
            )
            after = datetime.now(UTC)
            assert task.disposition == "shipped"
            assert task.pr_url == "http://x"
            assert task.completed_at is not None
            assert before <= task.completed_at <= after

    def test_terminal_stamps_none_disposition_by_default(self) -> None:
        """Terminal transition with no disposition kwarg stamps disposition=None."""
        task = TicketTask(
            ticket_id="T-dsp2", client="genhealth", status=QueueItemStatus.PENDING
        )
        transition_task_status(task, QueueItemStatus.COMPLETED)
        assert task.disposition is None
        assert task.pr_url is None
        assert task.completed_at is not None

    def test_reset_clears_disposition(self) -> None:
        """PENDING and CANCELLED clear disposition/pr_url/completed_at."""
        for reset_status in (QueueItemStatus.PENDING, QueueItemStatus.CANCELLED):
            task = TicketTask(
                ticket_id="T-reset",
                client="genhealth",
                status=QueueItemStatus.COMPLETED,
                disposition="shipped",
                pr_url="http://x",
                completed_at=datetime.now(UTC),
            )
            transition_task_status(task, reset_status)
            assert task.disposition is None, f"expected None after {reset_status}"
            assert task.pr_url is None
            assert task.completed_at is None

    def test_running_leaves_disposition_untouched(self) -> None:
        """RUNNING transition does not modify disposition fields."""
        ts = datetime.now(UTC)
        task = TicketTask(
            ticket_id="T-run",
            client="genhealth",
            status=QueueItemStatus.COMPLETED,
            disposition="shipped",
            pr_url="http://x",
            completed_at=ts,
        )
        transition_task_status(task, QueueItemStatus.RUNNING)
        assert task.disposition == "shipped"
        assert task.pr_url == "http://x"
        assert task.completed_at == ts

    def test_clears_escalation_fields_unconditionally(self) -> None:
        """Any transition clears escalation_parked_at/fired_at (#1015, Q5)."""
        for status in QueueItemStatus:
            task = TicketTask(
                ticket_id="T-esc",
                client="genhealth",
                status=QueueItemStatus.PENDING,
                escalation_parked_at=datetime.now(UTC),
                escalation_fired_at=datetime.now(UTC),
            )
            transition_task_status(task, status)
            assert task.escalation_parked_at is None, (
                f"expected None after transition to {status}"
            )
            assert task.escalation_fired_at is None

    def test_transition_task_status_clears_stale_gate_latch_on_real_transition(
        self,
    ) -> None:
        """Any transition clears stale_gate_detected_at/blocked_on_pr (#1713),
        mirroring the escalation latch's unconditional-clear contract."""
        for status in QueueItemStatus:
            task = TicketTask(
                ticket_id="T-sg",
                client="genhealth",
                status=QueueItemStatus.PENDING,
                stale_gate_detected_at=datetime.now(UTC),
                blocked_on_pr=PrRef(number=42),
            )
            transition_task_status(task, status)
            assert task.stale_gate_detected_at is None, (
                f"expected None after transition to {status}"
            )
            assert task.blocked_on_pr is None, (
                f"expected None after transition to {status}"
            )

    def test_clears_codex_orphan_link_unconditionally(self) -> None:
        """Any transition clears the codex-orphan link + rescan backoff (#2307):
        they describe the current live-writer park episode only, so a
        same-status re-park also starts them clean."""
        for status in QueueItemStatus:
            task = TicketTask(
                ticket_id="T-co",
                client="genhealth",
                status=QueueItemStatus.BLOCKED_ON_USER,
                codex_orphan_session_id="sess-orphan",
                codex_orphan_rescan_next_eligible_at=datetime.now(UTC),
            )
            transition_task_status(task, status)
            assert task.codex_orphan_session_id is None, (
                f"expected None after transition to {status}"
            )
            assert task.codex_orphan_rescan_next_eligible_at is None

    def test_clears_advisory_note_unconditionally(self) -> None:
        """Any transition clears advisory_note (#1762).

        Same unconditional-clear contract as the escalation/stale-gate latches
        above, including a same-status re-assert: the note describes the row's
        current session binding, which a transition has just changed.
        """
        for status in QueueItemStatus:
            task = TicketTask(
                ticket_id="T-adv",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
                advisory_note="?session_mismatch",
            )
            transition_task_status(task, status)
            assert task.advisory_note is None, (
                f"expected None after transition to {status}"
            )

        same_status = TicketTask(
            ticket_id="T-adv-same",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            advisory_note="?session_mismatch",
        )
        transition_task_status(same_status, QueueItemStatus.RUNNING)
        assert same_status.advisory_note is None

    def test_clears_usage_limit_act_unconditionally(self) -> None:
        """Any transition clears the mid-turn usage-limit intent (#2324).

        The act's own final transition clears it in the same row write; any
        other transition dispositions the row out from under the act, which
        ends it.
        """
        intent = UsageLimitAct(
            session_id="sess-1",
            branch="park",
            started_at=datetime.now(UTC),
            reset_at=None,
            until=datetime.now(UTC),
        )
        for status in QueueItemStatus:
            task = TicketTask(
                ticket_id="T-ula",
                client="genhealth",
                status=QueueItemStatus.RUNNING,
                usage_limit_act=intent,
            )
            transition_task_status(task, status, unproductive=False)
            assert task.usage_limit_act is None, (
                f"expected None after transition to {status}"
            )

    def test_requeue_clears_disposition(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Requeued task clears disposition, pr_url, and completed_at."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(ticket_id="GEN-RQ")
        task.disposition = "dirty_worktree"
        task.completed_at = datetime.now(UTC)
        save_dev_queue(DevQueueStore(tasks=[task]))
        requeue_ticket("GEN-RQ", "genhealth")
        store = load_dev_queue()
        requeued = store.tasks[0]
        assert requeued.status == QueueItemStatus.PENDING
        assert requeued.disposition is None
        assert requeued.completed_at is None

    def test_requeue_clears_escalation_fields(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Requeued task clears escalation_parked_at/fired_at (#1015, Q5)."""
        from cw.dev_queue import requeue_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(ticket_id="GEN-RQ-ESC")
        task.escalation_parked_at = datetime.now(UTC)
        task.escalation_fired_at = datetime.now(UTC)
        save_dev_queue(DevQueueStore(tasks=[task]))
        requeue_ticket("GEN-RQ-ESC", "genhealth")
        store = load_dev_queue()
        requeued = store.tasks[0]
        assert requeued.escalation_parked_at is None
        assert requeued.escalation_fired_at is None

    def test_cancel_clears_disposition(self, tmp_config_dir: Path) -> None:
        """Stamped task cancelled → disposition/pr_url/completed_at cleared."""
        task = TicketTask(
            ticket_id="GEN-CXL",
            client="claude-workspace",
            status=QueueItemStatus.RUNNING,
            session_id="sess-cxl",
            disposition="abandoned",
            completed_at=datetime.now(UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        cancel_task_for_session("sess-cxl")
        store = load_dev_queue()
        cancelled = store.tasks[0]
        assert cancelled.status == QueueItemStatus.CANCELLED
        assert cancelled.disposition is None
        assert cancelled.completed_at is None

    # -- task.transition producer (RFC 0008 W1, #978) -----------------------

    def test_emits_task_transition_on_terminal(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """A RUNNING→COMPLETED move emits one task.transition with full payload."""
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="T-TR1",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
            lane="default",
            stage=Stage.FINALIZE,
            session_id="sess-tr1",
        )
        transition_task_status(
            task,
            QueueItemStatus.COMPLETED,
            disposition="shipped",
            pr_url="http://pr/1",
        )
        assert len(events) == 1
        etype, payload, corr = events[0]
        assert etype == OrchestratorEventType.TASK_TRANSITION
        assert corr == "T-TR1"
        assert payload["ticket_id"] == "T-TR1"
        assert payload["client"] == "genhealth"
        assert payload["lane"] == "default"
        assert payload["stage"] == Stage.FINALIZE
        assert payload["old_status"] == QueueItemStatus.RUNNING
        assert payload["new_status"] == QueueItemStatus.COMPLETED
        assert payload["disposition"] == "shipped"
        assert payload["session_id"] == "sess-tr1"
        assert payload["pr_url"] == "http://pr/1"

    def test_no_transition_emit_on_same_status(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """new_status == old_status emits nothing (Decision 6, no-op guard)."""
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="T-TR2",
            client="genhealth",
            status=QueueItemStatus.PENDING,
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert events == []

    def test_emits_task_transition_reset_class(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """A terminal→PENDING (reset) move emits task.transition."""
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="T-TR3",
            client="genhealth",
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert len(events) == 1
        _, payload, _ = events[0]
        assert payload["old_status"] == QueueItemStatus.BLOCKED_ON_USER
        assert payload["new_status"] == QueueItemStatus.PENDING

    def test_emits_task_transition_park_class(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """A RUNNING→AWAITING_OPERATOR_SIGNOFF (park) move emits task.transition."""
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="T-TR4",
            client="genhealth",
            status=QueueItemStatus.RUNNING,
        )
        transition_task_status(task, QueueItemStatus.AWAITING_OPERATOR_SIGNOFF)
        assert len(events) == 1
        _, payload, _ = events[0]
        assert payload["new_status"] == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF


# ---------------------------------------------------------------------------
# TestDeriveDisposition
# ---------------------------------------------------------------------------


class TestDeriveDisposition:
    """Unit tests for _derive_disposition."""

    def setup_method(self) -> None:
        from cw.dev_queue import _derive_disposition

        self._derive = _derive_disposition

    def test_shipped(self) -> None:
        assert self._derive("shipped") == "shipped"

    def test_stage_complete(self) -> None:
        assert self._derive("stage_complete") == "stage_complete"

    def test_no_op(self) -> None:
        assert self._derive("no_op") == "no_op"

    def test_stage_failure_statuses(self) -> None:
        for s in ("blocked", "merge_gate_blocked", "scope_exceeded", "forbidden_area"):
            assert self._derive(s) == s

    def test_paused_for_user_input_statuses(self) -> None:
        for s in (
            "ambiguities_pending_resolution",
            "premises_pending_verification",
            "plan_pending_approval",
            "review_pending_approval",
        ):
            assert self._derive(s) == s

    def test_none_returns_abandoned(self) -> None:
        assert self._derive(None) == "abandoned"

    def test_unknown_returns_abandoned(self) -> None:
        assert self._derive("some_unknown_status") == "abandoned"

    def test_stale_dispatch_derives_verbatim(self) -> None:
        """#1862: STAGE_FAILURE_STATUSES membership composes in by reference."""
        assert self._derive("stale_dispatch") == "stale_dispatch"


# ---------------------------------------------------------------------------
# TestStaleDispatchDispositions (#1862)
# ---------------------------------------------------------------------------


class TestStaleDispatchDispositions:
    """The two #1862 disposition literals and their lockstep guards.

    The agent-emitted sentinel path and the code-side pre-dispatch gate park
    use DISTINCT literals (plan adopted assumption 7, #1729 precedent). One
    literal for both would put a gate-class park -- which hardcodes
    ``breadcrumbs=""`` and structurally cannot carry one -- into
    ``BREADCRUMB_ELIGIBLE_PAUSED_STATUSES``.
    """

    def test_status_derived_disposition_value(self) -> None:
        from cw.dev_queue import STALE_DISPATCH_DISPOSITION

        assert STALE_DISPATCH_DISPOSITION == "stale_dispatch"

    def test_status_derived_disposition_is_a_status_member(self) -> None:
        from typing import get_args

        from cw.auto_dev_result import Status
        from cw.dev_queue import STALE_DISPATCH_DISPOSITION

        assert STALE_DISPATCH_DISPOSITION in get_args(Status)

    def test_gate_disposition_value(self) -> None:
        from cw.dev_queue import STALE_DISPATCH_GATE_DISPOSITION

        assert STALE_DISPATCH_GATE_DISPOSITION == "stale_dispatch_gate"

    def test_gate_disposition_is_never_a_status_member(self) -> None:
        """Inverse lockstep guard: the gate literal must not collapse into
        the Status-derived set (adopted assumption 7)."""
        from typing import get_args

        from cw.auto_dev_result import Status
        from cw.dev_queue import STALE_DISPATCH_GATE_DISPOSITION

        assert STALE_DISPATCH_GATE_DISPOSITION not in get_args(Status)

    def test_gate_disposition_is_not_breadcrumb_eligible(self) -> None:
        from cw.dev_queue import STALE_DISPATCH_GATE_DISPOSITION
        from cw.dispatch import BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

        assert (
            STALE_DISPATCH_GATE_DISPOSITION not in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        )

    def test_pre_dispatch_stale_pr_reason_value(self) -> None:
        from cw.dev_queue.dispositions import _PRE_DISPATCH_STALE_PR_REASON

        assert _PRE_DISPATCH_STALE_PR_REASON == "pr_already_open_pre_dispatch"

    def test_gate_park_stamps_disposition_without_charging_attempt(self) -> None:
        """The code-side park: BLOCKED_ON_USER, no unproductive charge, no pr_url."""
        from cw.dev_queue import (
            STALE_DISPATCH_GATE_DISPOSITION,
            transition_task_status,
        )
        from cw.dev_queue.dispositions import _PRE_DISPATCH_STALE_PR_REASON

        task = TicketTask(
            ticket_id="GEN-1862-park",
            client="test-client",
            status=QueueItemStatus.PENDING,
        )
        transition_task_status(
            task,
            QueueItemStatus.BLOCKED_ON_USER,
            disposition=STALE_DISPATCH_GATE_DISPOSITION,
            blocked_reason=_PRE_DISPATCH_STALE_PR_REASON,
            unproductive=False,
        )
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "stale_dispatch_gate"
        assert task.blocked_reason == _PRE_DISPATCH_STALE_PR_REASON
        assert task.completed_at is not None
        assert task.pr_url is None
        assert task.unproductive_attempts == 0


class TestTrackerMcpGateDisposition:
    """The #2442 pre-dispatch tracker-MCP gate's literals and set membership."""

    def test_gate_disposition_value(self) -> None:
        from cw.dev_queue import TRACKER_MCP_GATE_DISPOSITION

        assert TRACKER_MCP_GATE_DISPOSITION == "tracker_mcp_gate"

    def test_pre_dispatch_reason_value(self) -> None:
        from cw.dev_queue import _PRE_DISPATCH_TRACKER_MCP_REASON

        assert (
            _PRE_DISPATCH_TRACKER_MCP_REASON == "tracker_mcp_unavailable_pre_dispatch"
        )

    def test_gate_disposition_is_not_a_hold_disposition(self) -> None:
        """Clears by fixing the branch's settings file or re-dispatching, not
        by a blanket "proceed anyway" -- same rule as stale_dispatch_gate."""
        from cw.dev_queue import HOLD_DISPOSITIONS, TRACKER_MCP_GATE_DISPOSITION

        assert TRACKER_MCP_GATE_DISPOSITION not in HOLD_DISPOSITIONS

    def test_gate_disposition_is_never_a_status_member(self) -> None:
        from typing import get_args

        from cw.auto_dev_result import Status
        from cw.dev_queue import TRACKER_MCP_GATE_DISPOSITION

        assert TRACKER_MCP_GATE_DISPOSITION not in get_args(Status)

    def test_gate_disposition_is_not_breadcrumb_eligible(self) -> None:
        from cw.dev_queue import TRACKER_MCP_GATE_DISPOSITION
        from cw.dispatch import BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

        assert TRACKER_MCP_GATE_DISPOSITION not in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

    def test_pre_dispatch_reason_is_a_known_blocker_reason(self) -> None:
        from cw.auto_dev_result import KNOWN_BLOCKER_REASONS
        from cw.dev_queue import _PRE_DISPATCH_TRACKER_MCP_REASON

        assert _PRE_DISPATCH_TRACKER_MCP_REASON in KNOWN_BLOCKER_REASONS


_ADOPTION_VOCAB = [
    ("ADOPTED_HEAD_DRIFT_DISPOSITION", "adopted_head_drift"),
    ("LEGACY_ADOPT_PR_NOT_GREEN_DISPOSITION", "adopt_pr_not_green"),
    ("ADOPT_PR_STATE_UNKNOWN_DISPOSITION", "adopt_pr_state_unknown"),
]
_ADOPTION_REASONS = [
    ("_PRE_DISPATCH_ADOPTED_HEAD_DRIFT_REASON", "adopted_head_moved_pre_dispatch"),
    (
        "_PRE_DISPATCH_ADOPT_PR_STATE_UNKNOWN_REASON",
        "adopt_pr_state_unknown_at_intake",
    ),
]


class TestAdoptionDispositions:
    """The #2943 (RFC 0016) adoption parks' literals and set membership."""

    @pytest.mark.parametrize(("name", "value"), _ADOPTION_VOCAB + _ADOPTION_REASONS)
    def test_literal_value(self, name: str, value: str) -> None:
        import cw.dev_queue

        assert getattr(cw.dev_queue, name) == value

    @pytest.mark.parametrize(("name", "_value"), _ADOPTION_VOCAB)
    def test_is_not_a_hold_disposition(self, name: str, _value: str) -> None:
        """Concierge's false-park auto-requeue must never re-dispatch these."""
        import cw.dev_queue
        from cw.dev_queue import HOLD_DISPOSITIONS

        assert getattr(cw.dev_queue, name) not in HOLD_DISPOSITIONS

    @pytest.mark.parametrize(("name", "_value"), _ADOPTION_VOCAB)
    def test_is_never_a_status_member(self, name: str, _value: str) -> None:
        from typing import get_args

        import cw.dev_queue
        from cw.auto_dev_result import Status

        assert getattr(cw.dev_queue, name) not in get_args(Status)

    @pytest.mark.parametrize(("name", "_value"), _ADOPTION_VOCAB)
    def test_is_not_breadcrumb_eligible(self, name: str, _value: str) -> None:
        import cw.dev_queue
        from cw.dispatch import BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

        assert getattr(cw.dev_queue, name) not in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES


# ---------------------------------------------------------------------------
# TestHoldAwareDisposition
# ---------------------------------------------------------------------------


class TestHoldAwareDisposition:
    """Unit tests for _hold_aware_disposition and the HOLD_DISPOSITIONS namespace.

    RFC 0011 A1 (#1254): a strict superset of _derive_disposition -- an
    operator-unavailable blocker reason wins over the verbatim status mapping.
    """

    def setup_method(self) -> None:
        from cw.dev_queue import _hold_aware_disposition

        self._derive = _hold_aware_disposition

    def test_operator_unavailable_reason_returns_awaiting_operator(self) -> None:
        assert self._derive("blocked", "operator_unavailable") == "awaiting_operator"

    def test_push_auth_failed_reason_returns_awaiting_operator(self) -> None:
        assert (
            self._derive("merge_gate_blocked", "push_auth_failed")
            == "awaiting_operator"
        )

    def test_non_hold_blocker_reason_falls_through_to_derive_disposition(self) -> None:
        assert self._derive("blocked", "agent_block") == "blocked"

    def test_none_blocker_reason_falls_through(self) -> None:
        assert self._derive("blocked", None) == "blocked"

    def test_hold_dispositions_contains_awaiting_operator(self) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION, HOLD_DISPOSITIONS

        assert AWAITING_OPERATOR_DISPOSITION in HOLD_DISPOSITIONS
        # RFC 0011 A3 (#1160) extended this frozenset in place with
        # FINALIZE_GATE_HELD_DISPOSITION rather than adding a parallel set.
        assert len(HOLD_DISPOSITIONS) == 2

    def test_awaiting_operator_disposition_value(self) -> None:
        from cw.dev_queue import AWAITING_OPERATOR_DISPOSITION

        assert AWAITING_OPERATOR_DISPOSITION == "awaiting_operator"

    def test_review_engine_unsupported_reason_returns_its_own_disposition(
        self,
    ) -> None:
        """#3216: the unsupported-backend park maps to its own disposition."""
        from cw.dev_queue import (
            HOLD_DISPOSITIONS,
            REVIEW_ENGINE_UNSUPPORTED_DISPOSITION,
        )

        assert (
            self._derive("blocked", "review_engine_unsupported_backend")
            == "review_engine_unsupported_backend"
            == REVIEW_ENGINE_UNSUPPORTED_DISPOSITION
        )
        assert REVIEW_ENGINE_UNSUPPORTED_DISPOSITION not in HOLD_DISPOSITIONS
        assert len(HOLD_DISPOSITIONS) == 2

    def test_gate_timeout_reason_returns_its_own_disposition(self) -> None:
        """#3372: the reuse-path gate-timeout park maps to its own disposition.

        It is neither a hold, nor a drain, nor an operator-unavailable reason.
        """
        from cw.auto_dev_result import (
            GATE_TIMEOUT_BLOCKER_REASON,
            OPERATOR_UNAVAILABLE_BLOCKER_REASONS,
        )
        from cw.dev_queue import (
            DRAIN_DISPOSITIONS,
            GATE_TIMEOUT_DISPOSITION,
            HOLD_DISPOSITIONS,
        )

        assert (
            self._derive("blocked", GATE_TIMEOUT_BLOCKER_REASON)
            == GATE_TIMEOUT_DISPOSITION
            == "gate_timeout"
        )
        assert GATE_TIMEOUT_DISPOSITION not in HOLD_DISPOSITIONS
        assert len(HOLD_DISPOSITIONS) == 2
        assert GATE_TIMEOUT_DISPOSITION not in DRAIN_DISPOSITIONS
        assert GATE_TIMEOUT_BLOCKER_REASON not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS

    def test_gate_not_run_reason_returns_its_own_disposition(self) -> None:
        """A gate job that was not run maps to its own disposition.

        Like gate_timeout: not a hold, not a drain, not an operator-unavailable
        reason, and distinct from the gate_timeout disposition stored rows keep.
        """
        from cw.auto_dev_result import (
            GATE_NOT_RUN_BLOCKER_REASON,
            OPERATOR_UNAVAILABLE_BLOCKER_REASONS,
        )
        from cw.dev_queue import (
            DRAIN_DISPOSITIONS,
            GATE_NOT_RUN_DISPOSITION,
            GATE_TIMEOUT_DISPOSITION,
            HOLD_DISPOSITIONS,
        )

        assert (
            self._derive("blocked", GATE_NOT_RUN_BLOCKER_REASON)
            == GATE_NOT_RUN_DISPOSITION
            == "gate_not_run"
        )
        not_run: str = GATE_NOT_RUN_DISPOSITION
        assert not_run != GATE_TIMEOUT_DISPOSITION
        assert GATE_NOT_RUN_DISPOSITION not in HOLD_DISPOSITIONS
        assert len(HOLD_DISPOSITIONS) == 2
        assert GATE_NOT_RUN_DISPOSITION not in DRAIN_DISPOSITIONS
        assert GATE_NOT_RUN_BLOCKER_REASON not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS

    def test_awaiting_ci_evidence_reason_returns_its_own_disposition(self) -> None:
        """#3618: the CI-evidence park maps to its own disposition.

        Not a hold, not a drain, not an operator-unavailable reason.
        """
        from cw.auto_dev_result import (
            AWAITING_CI_EVIDENCE_BLOCKER_REASON,
            OPERATOR_UNAVAILABLE_BLOCKER_REASONS,
        )
        from cw.dev_queue import (
            AWAITING_CI_EVIDENCE_DISPOSITION,
            DRAIN_DISPOSITIONS,
            HOLD_DISPOSITIONS,
        )

        assert (
            self._derive("blocked", AWAITING_CI_EVIDENCE_BLOCKER_REASON)
            == AWAITING_CI_EVIDENCE_DISPOSITION
            == "awaiting_ci_evidence"
        )
        assert AWAITING_CI_EVIDENCE_DISPOSITION not in HOLD_DISPOSITIONS
        assert AWAITING_CI_EVIDENCE_DISPOSITION not in DRAIN_DISPOSITIONS
        assert (
            AWAITING_CI_EVIDENCE_BLOCKER_REASON
            not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS
        )


# ---------------------------------------------------------------------------
# TestMustFixMechanicallyRejectedDisposition (#1714)
# ---------------------------------------------------------------------------


class TestMustFixMechanicallyRejectedDisposition:
    """Set-membership contract for REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION.

    Deliberately NOT inside ``TestHoldAwareDisposition``: #1714 does not extend
    ``_hold_aware_disposition``. The new disposition is stamped directly by
    ``dispatch.routing.stage_failure._park_must_fix_mechanically_rejected``, never
    derived
    from a (status, blocker_reason) pair.
    """

    def test_disposition_value(self) -> None:
        from cw.dev_queue import REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION

        assert (
            REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION
            == "codex_must_fix_mechanically_rejected"
        )

    def test_disposition_excluded_from_hold(self) -> None:
        # R2.2: a hold means "parked pending a human/dependency, not pending a
        # fix". A dropped MUST_FIX IS pending a fix (re-run review with the
        # finding adjudicated), so it must not join the hold namespace — which
        # would also make it concierge-false-park-eligible.
        from cw.dev_queue import (
            HOLD_DISPOSITIONS,
            REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION,
        )

        assert (
            REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION not in HOLD_DISPOSITIONS
        )
        # Unchanged by #1714 — this ticket adds no HOLD_DISPOSITIONS member.
        assert len(HOLD_DISPOSITIONS) == 2

    def test_hold_aware_disposition_is_not_extended(self) -> None:
        # Negative proof that the round-1 mechanism was NOT implemented: the
        # generic verbatim stamp still applies to this reason, which is exactly
        # why routing.py needs its own dedicated park helper.
        from cw.dev_queue import _hold_aware_disposition

        assert (
            _hold_aware_disposition("blocked", "codex_must_fix_mechanically_rejected")
            == "blocked"
        )


# ---------------------------------------------------------------------------
# TestExtractPrUrl
# ---------------------------------------------------------------------------


class TestExtractPrUrl:
    """Unit tests for _extract_pr_url."""

    def setup_method(self) -> None:
        from cw.dev_queue import _extract_pr_url

        self._extract = _extract_pr_url

    def test_extracts_url_from_pr_dict(self) -> None:
        result: dict[str, object] = {
            "pr": {"url": "https://github.com/foo/bar/pull/42"}
        }
        assert self._extract(result) == "https://github.com/foo/bar/pull/42"

    def test_none_when_no_pr(self) -> None:
        assert self._extract({"status": "no_op"}) is None

    def test_none_when_pr_is_none(self) -> None:
        assert self._extract({"pr": None}) is None

    def test_none_for_none_input(self) -> None:
        assert self._extract(None) is None

    def test_none_when_pr_url_missing(self) -> None:
        assert self._extract({"pr": {}}) is None


class TestExtractPrUrlOrInfo:
    """Unit tests for _extract_pr_url_or_info (#1713)."""

    def setup_method(self) -> None:
        from cw.dev_queue import _extract_pr_url_or_info

        self._extract = _extract_pr_url_or_info

    def test_prefers_pr_dict_over_pr_info(self) -> None:
        """When `pr` is already populated (shipped/merge_pending shape), it
        wins over pr_info -- the fallback is never consulted."""
        result: dict[str, object] = {
            "pr": {"url": "https://github.com/foo/bar/pull/1"},
            "pr_info": {"url": "https://github.com/foo/bar/pull/2"},
        }
        assert self._extract(result) == "https://github.com/foo/bar/pull/1"

    def test_falls_back_to_pr_info_when_pr_is_null(self) -> None:
        """automerge_not_armed shape: pr=null (schema-forbidden non-null),
        pr_info carries the real PR."""
        result: dict[str, object] = {
            "pr": None,
            "pr_info": {"url": "https://github.com/foo/bar/pull/77"},
        }
        assert self._extract(result) == "https://github.com/foo/bar/pull/77"

    def test_none_for_none_input(self) -> None:
        assert self._extract(None) is None

    def test_none_when_pr_info_missing(self) -> None:
        assert self._extract({"pr": None}) is None

    def test_none_when_pr_info_not_a_dict(self) -> None:
        assert self._extract({"pr": None, "pr_info": "not-a-dict"}) is None

    def test_none_when_pr_info_url_missing(self) -> None:
        assert self._extract({"pr": None, "pr_info": {"number": 5}}) is None


# ---------------------------------------------------------------------------
# TestStageRegress
# ---------------------------------------------------------------------------


def _make_stage_task(
    stage: Stage = Stage.FINALIZE,
    worktree_path: Path | None = None,
    stage_high_water: Stage | None = None,
) -> TicketTask:
    return _make_ticket_task(
        ticket_id="REGRESS-1",
        client="test-client",
        status=QueueItemStatus.RUNNING,
        stage=stage,
        worktree_path=worktree_path,
        stage_high_water=stage_high_water,
    )


def _ledger_grant(task: TicketTask) -> ScopeGrant:
    """A grant that binds to *task*'s identity."""
    return make_grant(
        client=task.client,
        ticket_id=task.ticket_id,
        row_created_at=task.created_at,
        head=_APPROVED_HEAD,
        paths=["src/a.py"],
    )


class TestStageRegress:
    """Unit tests for _stage_regress (GitHub #770)."""

    def test_sets_target_stage(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        _stage_regress(task, Stage.IMPL)
        assert task.stage == Stage.IMPL

    def test_increments_regress_attempts(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task()
        assert task.regress_attempts == 0
        _stage_regress(task, Stage.IMPL)
        assert task.regress_attempts == 1
        task.status = QueueItemStatus.RUNNING
        _stage_regress(task, Stage.IMPL)
        assert task.regress_attempts == 2

    def test_sets_pending(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task()
        _stage_regress(task, Stage.IMPL)
        assert task.status == QueueItemStatus.PENDING

    def test_sets_regressed_into_stage(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        assert task.regressed_into_stage is None
        _stage_regress(task, Stage.IMPL)
        assert task.regressed_into_stage == Stage.IMPL

    def test_regress_into_plan_clears_plan_approved_at(self) -> None:
        """A regress INTO the plan stage is a re-plan: the prior operator
        approval must not auto-clear the next Large-scope gate (#2102)."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.IMPL)
        task.plan_approved_at = datetime(2026, 9, 4, tzinfo=UTC)
        task.plan_approved_fingerprint = "f" * 64
        _stage_regress(task, Stage.PLAN)
        assert task.plan_approved_at is None
        assert task.plan_approved_fingerprint is None

    def test_regress_into_plan_clears_the_scope_grant_ledger(self) -> None:
        """#3772: a re-plan changes the plan of record, so no grant binds it."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.IMPL)
        task.scope_grants = [_ledger_grant(task)]
        _stage_regress(task, Stage.PLAN)
        assert task.scope_grants == []

    @pytest.mark.parametrize(
        "target", [Stage.IMPL, Stage.REVIEW], ids=["impl", "review"]
    )
    def test_regress_into_a_later_stage_keeps_the_scope_grant_ledger(
        self, target: Stage
    ) -> None:
        """#3772: a REVIEW-to-IMPL repair (and a re-review) must keep the grants."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        grants = [_ledger_grant(task)]
        task.scope_grants = list(grants)
        _stage_regress(task, target)
        assert task.scope_grants == grants

    def test_regress_into_non_plan_stage_keeps_plan_approved_at(self) -> None:
        """Rule 5a's FINALIZE->IMPL self-heal does not touch the plan and
        must not revoke its approval."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        stamped = datetime(2026, 9, 4, tzinfo=UTC)
        task.plan_approved_at = stamped
        task.plan_approved_fingerprint = "f" * 64
        _stage_regress(task, Stage.IMPL)
        assert task.plan_approved_at == stamped
        assert task.plan_approved_fingerprint == "f" * 64

    def test_regress_into_review_clears_must_fix_override(self) -> None:
        """#2205: a regress into REVIEW means a re-review, which supersedes the
        verdict the operator's MUST_FIX override was bound to."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        task.must_fix_override = _must_fix_override()
        _stage_regress(task, Stage.REVIEW)
        assert task.must_fix_override is None

    def test_regress_into_non_review_stage_keeps_must_fix_override(self) -> None:
        """Only a regress INTO REVIEW clears it; a FINALIZE->IMPL self-heal
        moves HEAD, which check_must_fix_override.py already refuses."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        override = _must_fix_override()
        task.must_fix_override = override
        _stage_regress(task, Stage.IMPL)
        assert task.must_fix_override == override

    @pytest.mark.parametrize("target", [Stage.IMPL, Stage.REVIEW])
    def test_regress_clears_review_approval_for_any_target(self, target: Stage) -> None:
        """#2767: any regress re-runs work the review approval was bound to, so
        the record is cleared whatever the target stage."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        _stamp_review_record(task)
        _stage_regress(task, target)
        _assert_no_review_record(task)

    def test_same_stage_review_requeue_clears_review_approval(self) -> None:
        """#2767: a same-stage REVIEW requeue starts a new review round."""
        from cw.dev_queue.lifecycle import _reset_for_same_stage_requeue

        task = _make_blocked_task(stage=Stage.REVIEW)
        _stamp_review_record(task)
        _reset_for_same_stage_requeue(task)
        _assert_no_review_record(task)

    def test_same_stage_finalize_requeue_keeps_review_approval(self) -> None:
        """#2767: a FINALIZE re-run re-checks the record at Step 4.0; it must
        survive so a valid approval still ships."""
        from cw.dev_queue.lifecycle import _reset_for_same_stage_requeue

        task = _make_blocked_task(stage=Stage.FINALIZE)
        _stamp_review_record(task)
        _reset_for_same_stage_requeue(task)
        assert task.review_approver_kind == "operator"
        assert task.review_approved_sha == _REVIEWED_SHA
        assert task.review_approved_at is not None

    def test_must_fix_override_survives_pending_reset(self) -> None:
        """#2205: `requeue --stage finalize` resets the row to PENDING, which
        clears blocked_reason -- the override must outlive that reset."""
        from cw.dev_queue import transition_task_status

        task = _make_blocked_task(
            stage=Stage.REVIEW, blocked_reason="codex_must_fix_findings"
        )
        override = _must_fix_override()
        task.must_fix_override = override
        transition_task_status(task, QueueItemStatus.PENDING)
        assert task.blocked_reason is None
        assert task.must_fix_override == override

    def test_sets_pending_operator_comment(self) -> None:
        """#1730: the shared stamp point also raises the pending-send-back marker."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.FINALIZE)
        assert task.pending_operator_comment is False
        _stage_regress(task, Stage.IMPL)
        assert task.pending_operator_comment is True

    def test_pending_operator_comment_stamped_regardless_of_target_stage(self) -> None:
        """#1730: the stamp is unconditional (like regressed_into_stage) -- the
        stage gate lives at the CONSUMPTION site (dispatch/claim.py), not here."""
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.REVIEW)
        _stage_regress(task, Stage.PLAN)
        assert task.pending_operator_comment is True

    def test_regress_attempts_sticky_but_regressed_into_stage_is_not(self) -> None:
        """#1794 R1: regress_attempts is cumulative/sticky across a ticket's life
        (bounds the FINALIZE self-heal cap, dispatch/routing.py);
        regressed_into_stage is per-arrival and must NOT leak into a later,
        unrelated forward advance into the same stage. This is the exact
        false-positive the prior (rejected) draft's design would have produced.
        """
        from cw.dev_queue import _advance_task_pointer, _stage_regress

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.REVIEW)

        # Operator regress: REVIEW -> PLAN.
        _stage_regress(task, Stage.PLAN)
        assert task.regress_attempts == 1
        assert task.regressed_into_stage == Stage.PLAN

        # Dispatch spawns the PLAN session (src/cw/dispatch/claim.py consumes
        # and clears the per-arrival marker before the session ever runs).
        task.regressed_into_stage = None

        # Ordinary forward advance (approve_ticket's path): PLAN -> IMPL.
        task.status = QueueItemStatus.RUNNING
        _advance_task_pointer(task, stages, client=no_stop_client())

        assert task.stage == Stage.IMPL
        # Cumulative counter correctly still nonzero (bounds FINALIZE self-heal).
        assert task.regress_attempts == 1
        # Per-arrival marker correctly absent: this IMPL entry is an ordinary
        # forward approve, not a regress.
        assert task.regressed_into_stage is None

    def test_sets_finalize_regress_branch_head_only_from_finalize_origin(self) -> None:
        """#1717: regressing FROM FINALIZE stamps finalize_regress_branch_head
        with the pre-regress stage_base_ref (the branch-head oracle used later
        by REVIEW's repeat-detection read); regressing from any other stage
        leaves the field untouched (None), since only the FINALIZE self-heal
        round trip (#770) is what #1717 needs to detect a repeat for."""
        from cw.dev_queue import _stage_regress

        finalize_task = _make_stage_task(stage=Stage.FINALIZE)
        finalize_task.stage_base_ref = "deadbeef"
        assert finalize_task.finalize_regress_branch_head is None
        _stage_regress(finalize_task, Stage.IMPL)
        assert finalize_task.finalize_regress_branch_head == "deadbeef"
        # stage_base_ref itself is still cleared, same as before #1717.
        assert finalize_task.stage_base_ref is None

        review_task = _make_stage_task(stage=Stage.REVIEW)
        review_task.stage_base_ref = "cafef00d"
        _stage_regress(review_task, Stage.PLAN)
        assert review_task.finalize_regress_branch_head is None

    def test_stamps_merge_conflict_detected_only_from_finalize_origin(self) -> None:
        """#2421: the caller-measured flag rides alongside the branch-head
        oracle -- stamped only on a FINALIZE-origin regress, defaulted False
        when the caller passes nothing."""
        from cw.dev_queue import _stage_regress

        finalize_task = _make_stage_task(stage=Stage.FINALIZE)
        _stage_regress(finalize_task, Stage.IMPL, merge_conflict_detected=True)
        assert finalize_task.finalize_regress_merge_conflict_detected is True

        default_task = _make_stage_task(stage=Stage.FINALIZE)
        _stage_regress(default_task, Stage.IMPL)
        assert default_task.finalize_regress_merge_conflict_detected is False

        review_task = _make_stage_task(stage=Stage.REVIEW)
        _stage_regress(review_task, Stage.IMPL, merge_conflict_detected=True)
        assert review_task.finalize_regress_merge_conflict_detected is False

    def test_clears_session_id(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task()
        task.session_id = "abc123"
        _stage_regress(task, Stage.IMPL)
        assert task.session_id is None

    def test_clears_stage_base_ref(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task()
        task.stage_base_ref = "deadbeef"
        _stage_regress(task, Stage.IMPL)
        assert task.stage_base_ref is None

    def test_preserves_worktree_path(self) -> None:
        from pathlib import Path

        from cw.dev_queue import _stage_regress

        wt = Path("/some/worktree/path")
        task = _make_stage_task(worktree_path=wt)
        _stage_regress(task, Stage.IMPL)
        assert task.worktree_path == wt

    def test_emits_stage_changed_regress(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """_stage_regress emits exactly one task.stage_changed direction=regress."""
        from cw.dev_queue import _stage_regress

        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )
        task = _make_stage_task(stage=Stage.FINALIZE)
        _stage_regress(task, Stage.IMPL)
        assert len(events) == 1
        etype, payload, corr = events[0]
        assert etype == OrchestratorEventType.TASK_STAGE_CHANGED
        assert corr == "REGRESS-1"
        assert payload["ticket_id"] == "REGRESS-1"
        assert payload["client"] == "test-client"
        assert payload["old_stage"] == Stage.FINALIZE
        assert payload["new_stage"] == Stage.IMPL
        assert payload["direction"] == "regress"


class TestStageHighWaterStamping:
    """Unit tests for stage_high_water stamping (GitHub #1361)."""

    def test_advance_raises_high_water_from_none(self) -> None:
        from cw.dev_queue import _advance_task_pointer

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.HARDEN, stage_high_water=None)
        _advance_task_pointer(task, stages, client=no_stop_client())
        assert task.stage_high_water == Stage.PLAN

    def test_advance_harden_plan_impl_sets_high_water_to_impl(self) -> None:
        from cw.dev_queue import _advance_task_pointer

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.HARDEN, stage_high_water=None)
        _advance_task_pointer(task, stages, client=no_stop_client())  # HARDEN -> PLAN
        task.status = QueueItemStatus.RUNNING
        _advance_task_pointer(task, stages, client=no_stop_client())  # PLAN -> IMPL
        assert task.stage_high_water == Stage.IMPL

    def test_advance_does_not_lower_high_water(self) -> None:
        from cw.dev_queue import _advance_task_pointer

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.HARDEN, stage_high_water=Stage.REVIEW)
        _advance_task_pointer(task, stages, client=no_stop_client())  # HARDEN -> PLAN
        assert task.stage_high_water == Stage.REVIEW

    def test_stage_regress_leaves_high_water_unchanged(self) -> None:
        from cw.dev_queue import _stage_regress

        task = _make_stage_task(stage=Stage.IMPL, stage_high_water=Stage.IMPL)
        _stage_regress(task, Stage.HARDEN)
        assert task.stage_high_water == Stage.IMPL

    def test_apply_requeue_stage_backward_leaves_high_water_unchanged(self) -> None:
        from pathlib import Path

        from cw.dev_queue import _apply_requeue_stage

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.IMPL, stage_high_water=Stage.IMPL)
        task.status = QueueItemStatus.BLOCKED_ON_USER
        client_cfg = ClientConfig(
            name="test-client", workspace_path=Path("test-workspace")
        )
        _apply_requeue_stage(
            task,
            stages,
            stage_override="harden",
            client_cfg=client_cfg,
            allow_regress=True,
            operator_release=True,
        )
        assert task.stage_high_water == Stage.IMPL

    def test_apply_requeue_stage_forward_raises_high_water(self) -> None:
        from pathlib import Path

        from cw.dev_queue import _apply_requeue_stage

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.PLAN, stage_high_water=Stage.PLAN)
        client_cfg = ClientConfig(
            name="test-client", workspace_path=Path("test-workspace")
        )
        _apply_requeue_stage(
            task,
            stages,
            stage_override="review",
            client_cfg=client_cfg,
            allow_regress=False,
            operator_release=True,
        )
        assert task.stage_high_water == Stage.REVIEW

    def test_apply_requeue_stage_forward_does_not_lower_high_water(self) -> None:
        from pathlib import Path

        from cw.dev_queue import _apply_requeue_stage

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.PLAN, stage_high_water=Stage.FINALIZE)
        client_cfg = ClientConfig(
            name="test-client", workspace_path=Path("test-workspace")
        )
        _apply_requeue_stage(
            task,
            stages,
            stage_override="review",
            client_cfg=client_cfg,
            allow_regress=False,
            operator_release=True,
        )
        assert task.stage_high_water == Stage.FINALIZE


class TestStampSalvageStage:
    """Unit tests for _stamp_salvage_stage (GitHub #1629)."""

    def test_forces_finalize_and_does_not_raise_high_water(self) -> None:
        from cw.dev_queue import _stamp_salvage_stage

        task = _make_stage_task(stage=Stage.IMPL, stage_high_water=Stage.IMPL)
        _stamp_salvage_stage(task)
        assert task.stage == Stage.FINALIZE
        # R1: high water stays put so stage_high_water != stage marks a row
        # salvaged before it ever reached finalize.
        assert task.stage_high_water == Stage.IMPL

    def test_does_not_touch_regressed_into_stage(self) -> None:
        """#1794: a terminal salvage stamp leaves any latent per-arrival marker
        inert -- the row is headed to COMPLETED, never re-dispatched off it."""
        from cw.dev_queue import _stamp_salvage_stage

        task = _make_stage_task(stage=Stage.IMPL, stage_high_water=Stage.IMPL)
        task.regressed_into_stage = Stage.IMPL
        _stamp_salvage_stage(task)
        assert task.regressed_into_stage == Stage.IMPL  # untouched, not read again

    def test_no_op_at_finalize(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        from cw.dev_queue import _stamp_salvage_stage

        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )
        task = _make_stage_task(stage=Stage.FINALIZE, stage_high_water=Stage.FINALIZE)
        _stamp_salvage_stage(task)
        assert task.stage == Stage.FINALIZE
        assert events == []

    def test_emits_task_stage_changed(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        from cw.dev_queue import _stamp_salvage_stage

        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )
        task = _make_stage_task(stage=Stage.PLAN, stage_high_water=Stage.PLAN)
        _stamp_salvage_stage(task)
        assert len(events) == 1
        etype, payload, corr = events[0]
        assert etype == OrchestratorEventType.TASK_STAGE_CHANGED
        assert corr == "REGRESS-1"
        assert payload["old_stage"] == Stage.PLAN
        assert payload["new_stage"] == Stage.FINALIZE
        assert payload["direction"] == "advance"

    def test_normally_routed_completion_stage_equals_high_water_at_finalize(
        self,
    ) -> None:
        """The routed path is unaffected: walking the pointer to FINALIZE
        leaves stage == stage_high_water, so only salvaged rows diverge."""
        from cw.dev_queue import _advance_task_pointer

        stages = [Stage.HARDEN, Stage.PLAN, Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
        task = _make_stage_task(stage=Stage.HARDEN, stage_high_water=None)
        for _ in range(len(stages) - 1):
            task.status = QueueItemStatus.RUNNING
            _advance_task_pointer(task, stages, client=no_stop_client())
        assert task.stage == Stage.FINALIZE
        assert task.stage_high_water == Stage.FINALIZE


class TestRegisterWatchedPr:
    """register_watched_pr idempotent insert (GitHub #1154, RFC 0011 S2, R7)."""

    def _watched(self, pr_number: int = 5, status: str = "active") -> WatchedPr:
        return WatchedPr(
            pr_url=f"https://github.com/foo/bar/pull/{pr_number}",
            repo="foo/bar",
            pr_number=pr_number,
            source="cli",
            status=status,  # type: ignore[arg-type]
        )

    def test_register_inserts_new_watched_pr(self, tmp_config_dir: Path) -> None:
        assert register_watched_pr(self._watched()) is True
        store = load_dev_queue()
        assert len(store.watched_prs) == 1
        assert store.watched_prs[0].pr_number == 5

    def test_register_idempotent_on_same_repo_pr_number(
        self, tmp_config_dir: Path
    ) -> None:
        assert register_watched_pr(self._watched()) is True
        assert register_watched_pr(self._watched()) is False
        assert len(load_dev_queue().watched_prs) == 1

    def test_register_allows_reregistration_after_dismissed(
        self, tmp_config_dir: Path
    ) -> None:
        save_dev_queue(DevQueueStore(watched_prs=[self._watched(status="dismissed")]))
        assert register_watched_pr(self._watched()) is True
        store = load_dev_queue()
        assert len(store.watched_prs) == 2
        assert any(w.status == "active" for w in store.watched_prs)

    def test_register_dedup_compares_repo_case_insensitively(
        self, tmp_config_dir: Path
    ) -> None:
        """#3634 R8: ``Foo/Bar`` #5 is the same PR as an active ``foo/bar`` #5."""
        save_dev_queue(DevQueueStore(watched_prs=[self._watched()]))
        mixed = self._watched().model_copy(update={"repo": "Foo/Bar"})
        assert register_watched_pr(mixed) is False
        assert len(load_dev_queue().watched_prs) == 1


class TestRegisterOrAdoptWatchedPr:
    """register_or_adopt_watched_pr (GitHub #1927): the ``client``-aware
    dedup ``register_watched_pr`` cannot provide on its own -- see the
    function's docstring for the silent-collision bug this closes."""

    def _watched(
        self,
        client: str | None,
        pr_number: int = 70,
        repo: str = "foo/bar",
    ) -> WatchedPr:
        return WatchedPr(
            pr_url=f"https://github.com/{repo}/pull/{pr_number}",
            repo=repo,
            pr_number=pr_number,
            client=client,
            source="stale_dispatch_park",
        )

    def test_inserts_when_no_existing_watch(self, tmp_config_dir: Path) -> None:
        assert register_or_adopt_watched_pr(self._watched("client-a")) == "inserted"
        store = load_dev_queue()
        assert len(store.watched_prs) == 1
        assert store.watched_prs[0].client == "client-a"

    def test_adopts_preexisting_null_client_watch_in_place(
        self, tmp_config_dir: Path
    ) -> None:
        """The common real-world collision: a pre-#1927 webhook/cli watch
        already exists for the same (repo, pr_number). Tagging it in place
        (rather than shadowing it) is what actually lets the park self-
        release, not merely what avoids a crash."""
        save_dev_queue(DevQueueStore(watched_prs=[self._watched(None)]))
        assert register_or_adopt_watched_pr(self._watched("client-a")) == "adopted"
        store = load_dev_queue()
        assert len(store.watched_prs) == 1
        assert store.watched_prs[0].client == "client-a"
        assert store.watched_prs[0].source == "stale_dispatch_park"

    def test_repo_match_is_case_insensitive_across_clients(
        self, tmp_config_dir: Path
    ) -> None:
        """#3634: ``Foo/Bar`` and ``foo/bar`` are one PR, so they collide."""
        save_dev_queue(DevQueueStore(watched_prs=[self._watched("client-a")]))
        mixed = self._watched("client-b", repo="Foo/Bar")
        assert register_or_adopt_watched_pr(mixed) == "collision"
        assert len(load_dev_queue().watched_prs) == 1

    def test_adoption_copies_cross_repo(self, tmp_config_dir: Path) -> None:
        """#3634: adopting a client-less watch also sets ``cross_repo``."""
        save_dev_queue(DevQueueStore(watched_prs=[self._watched(None, repo="o/r")]))
        cross = self._watched("client-a", repo="o/r").model_copy(
            update={"cross_repo": True}
        )
        assert register_or_adopt_watched_pr(cross) == "adopted"
        [watch] = load_dev_queue().watched_prs
        assert watch.client == "client-a"
        assert watch.cross_repo is True

    def test_already_active_for_same_client_is_a_no_op(
        self, tmp_config_dir: Path
    ) -> None:
        save_dev_queue(DevQueueStore(watched_prs=[self._watched("client-a")]))
        assert (
            register_or_adopt_watched_pr(self._watched("client-a")) == "already_active"
        )
        assert len(load_dev_queue().watched_prs) == 1

    def test_collision_with_different_client_neither_inserts_nor_mutates(
        self, tmp_config_dir: Path
    ) -> None:
        save_dev_queue(DevQueueStore(watched_prs=[self._watched("client-a")]))
        assert register_or_adopt_watched_pr(self._watched("client-b")) == "collision"
        store = load_dev_queue()
        assert len(store.watched_prs) == 1
        assert store.watched_prs[0].client == "client-a"

    @pytest.mark.parametrize(
        ("existing_client", "existing_status", "incoming_client", "expect_collision"),
        [
            ("client-a", "active", "client-b", True),
            ("client-a", "dismissed", "client-b", False),
            (None, "active", "client-b", False),
            ("client-a", "active", "client-a", False),
            ("client-a", "active", None, True),
        ],
    )
    def test_crud_and_hold_collision_paths_agree(
        self,
        tmp_config_dir: Path,
        existing_client: str | None,
        existing_status: str,
        incoming_client: str | None,
        expect_collision: bool,
    ) -> None:
        """The crud path and the dependency-hold path share one predicate
        (``watched_pr_collides``); both must give the same answer per case."""
        from cw.dev_queue.hold import _watch_collision

        existing = self._watched(existing_client).model_copy(
            update={"status": existing_status}
        )
        save_dev_queue(DevQueueStore(watched_prs=[existing]))
        # The no-client case is outside the hold path's signature; the shared
        # predicate it forwards to accepts None, which is what this case pins.
        collision = cast(
            "Callable[[DevQueueStore, str, int, str | None], WatchedPr | None]",
            _watch_collision,
        )
        hold_hit = collision(load_dev_queue(), "foo/bar", 70, incoming_client)
        result = register_or_adopt_watched_pr(self._watched(incoming_client))
        assert (result == "collision") is expect_collision
        assert (hold_hit is not None) is expect_collision

    def test_collision_emits_watched_pr_collision_event(
        self,
        tmp_config_dir: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        events = capture_events(
            "cw.dev_queue.crud", OrchestratorEventType.WATCHED_PR_COLLISION
        )
        save_dev_queue(
            DevQueueStore(watched_prs=[self._watched("client-a", repo="acme/shared")])
        )
        register_or_adopt_watched_pr(self._watched("client-b", repo="acme/shared"))
        assert len(events) == 1
        etype, payload, corr = events[0]
        assert etype == OrchestratorEventType.WATCHED_PR_COLLISION
        assert corr == "client-b"
        assert payload["client"] == "client-b"
        assert payload["repo"] == "acme/shared"
        assert payload["pr_number"] == 70
        assert payload["colliding_client"] == "client-a"
        assert payload["colliding_source"] == "stale_dispatch_park"

    def test_adoption_emits_no_event(
        self,
        tmp_config_dir: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        events = capture_events("cw.dev_queue.crud")
        save_dev_queue(DevQueueStore(watched_prs=[self._watched(None)]))
        register_or_adopt_watched_pr(self._watched("client-a"))
        assert events == []


class TestLaneStatsUnaffectedByWatchedPr:
    """Registering a watched PR must not shift lane slot accounting (R10)."""

    def test_lane_stats_identical_before_and_after_registration(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        client = ClientConfig(
            name="acme",
            workspace_path=tmp_path / "ws",
            default_branch="main",
            lanes=[LaneConfig(name="impl", max_parallel=2)],
        )
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1",
                        client="acme",
                        lane="impl",
                        status=QueueItemStatus.RUNNING,
                    ),
                    TicketTask(
                        ticket_id="GEN-2",
                        client="acme",
                        lane="impl",
                        status=QueueItemStatus.PENDING,
                    ),
                ]
            )
        )
        before = _lane_stats_for_client(client, load_dev_queue())
        register_watched_pr(
            WatchedPr(
                pr_url="https://github.com/foo/bar/pull/9",
                repo="foo/bar",
                pr_number=9,
                source="webhook",
            )
        )
        after = _lane_stats_for_client(client, load_dev_queue())
        assert before == after


# ---------------------------------------------------------------------------
# TestUnproductiveAttempts (GitHub #1750)
# ---------------------------------------------------------------------------


class TestUnproductiveAttempts:
    """The second, narrower attempt counter and its single increment seam.

    ``task.attempts`` counts every claim (and still gates the #756 per-stage
    validation_failed cap); ``task.unproductive_attempts`` counts only claims
    that exited RUNNING with no evidence of progress, and is what the global
    dispatch ceiling reads. See GitHub #1750 / #1727 / #1653.
    """

    def test_field_defaults_to_zero(self) -> None:
        task = TicketTask(ticket_id="GEN-1", client="acme")
        assert task.unproductive_attempts == 0

    def test_schema_version_bumped_to_32(self) -> None:
        assert DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_fills_unproductive_attempts_default(self) -> None:
        """migrate_dev_queue fills unproductive_attempts=0 on legacy rows (v32)."""
        raw: dict[str, object] = {
            "schema_version": 31,
            "tasks": [
                {
                    "ticket_id": "GEN-40",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["unproductive_attempts"] == 0
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION

    def test_migrate_preserves_existing_unproductive_attempts(self) -> None:
        """A non-zero counter survives a second migration pass (idempotent)."""
        raw: dict[str, object] = {
            "schema_version": 32,
            "tasks": [
                {
                    "ticket_id": "GEN-41",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "unproductive_attempts": 4,
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["unproductive_attempts"] == 4

    # -- the transition_task_status increment seam --------------------------

    def test_running_exit_charges_by_default(self) -> None:
        """The ~30 non-sentinel RUNNING-exit call sites charge with no change."""
        task = TicketTask(
            ticket_id="GEN-2", client="acme", status=QueueItemStatus.RUNNING
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert task.unproductive_attempts == 1

    def test_running_exit_does_not_charge_when_productive(self) -> None:
        task = TicketTask(
            ticket_id="GEN-3", client="acme", status=QueueItemStatus.RUNNING
        )
        transition_task_status(task, QueueItemStatus.PENDING, unproductive=False)
        assert task.unproductive_attempts == 0

    def test_non_running_exit_never_charges(self) -> None:
        """Only a RUNNING exit can charge — a park→park move must not."""
        task = TicketTask(
            ticket_id="GEN-4", client="acme", status=QueueItemStatus.BLOCKED_ON_USER
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert task.unproductive_attempts == 0

    def test_running_to_running_never_charges(self) -> None:
        """new_status == RUNNING is not an exit, so no charge."""
        task = TicketTask(
            ticket_id="GEN-5", client="acme", status=QueueItemStatus.RUNNING
        )
        transition_task_status(task, QueueItemStatus.RUNNING)
        assert task.unproductive_attempts == 0

    def test_charge_accumulates_across_exits(self) -> None:
        task = TicketTask(
            ticket_id="GEN-6", client="acme", status=QueueItemStatus.RUNNING
        )
        for _ in range(3):
            transition_task_status(task, QueueItemStatus.PENDING)
            task.status = QueueItemStatus.RUNNING
        assert task.unproductive_attempts == 3

    def test_attempts_is_untouched_by_the_seam(self) -> None:
        """The new counter is additive — raw attempts stays the claim counter."""
        task = TicketTask(
            ticket_id="GEN-7",
            client="acme",
            status=QueueItemStatus.RUNNING,
            attempts=5,
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert task.attempts == 5

    # -- durable audit record on the existing TASK_TRANSITION event ----------

    def test_transition_event_carries_charge_keys(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """Every charge leaves a durable audit record on the existing event."""
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="GEN-8", client="acme", status=QueueItemStatus.RUNNING
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert len(events) == 1
        _, payload, _ = events[0]
        assert payload["unproductive_attempts"] == 1
        assert payload["unproductive_charge"] is True

    def test_transition_event_records_a_declined_charge(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="GEN-9", client="acme", status=QueueItemStatus.RUNNING
        )
        transition_task_status(task, QueueItemStatus.COMPLETED, unproductive=False)
        assert len(events) == 1
        _, payload, _ = events[0]
        assert payload["unproductive_attempts"] == 0
        assert payload["unproductive_charge"] is False

    def test_transition_event_charge_is_none_off_a_non_running_exit(
        self, capture_events: Callable[..., list[CapturedEvent]]
    ) -> None:
        """None distinguishes "guard never fired" from "declined to charge"."""
        events = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_TRANSITION
        )
        task = TicketTask(
            ticket_id="GEN-10",
            client="acme",
            status=QueueItemStatus.BLOCKED_ON_USER,
            unproductive_attempts=2,
        )
        transition_task_status(task, QueueItemStatus.PENDING)
        assert len(events) == 1
        _, payload, _ = events[0]
        assert payload["unproductive_attempts"] == 2
        assert payload["unproductive_charge"] is None

    # -- the two stage-mutation chokepoints ---------------------------------

    def test_advance_task_pointer_never_charges(self) -> None:
        """A forward stage advance is productive by construction."""
        task = TicketTask(
            ticket_id="GEN-11",
            client="acme",
            status=QueueItemStatus.RUNNING,
            stage=Stage.PLAN,
        )
        _advance_task_pointer(
            task, [Stage.PLAN, Stage.IMPL, Stage.REVIEW], client=no_stop_client()
        )
        assert task.unproductive_attempts == 0
        assert task.stage == Stage.IMPL

    def test_advance_task_pointer_preserves_a_nonzero_counter(self) -> None:
        task = TicketTask(
            ticket_id="GEN-12",
            client="acme",
            status=QueueItemStatus.RUNNING,
            stage=Stage.PLAN,
            unproductive_attempts=3,
        )
        _advance_task_pointer(
            task, [Stage.PLAN, Stage.IMPL, Stage.REVIEW], client=no_stop_client()
        )
        assert task.unproductive_attempts == 3

    def test_stage_regress_never_charges(self) -> None:
        """A deliberate backward move is a stage change, not a wasted claim."""
        task = TicketTask(
            ticket_id="GEN-13",
            client="acme",
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
        )
        _stage_regress(task, Stage.IMPL)
        assert task.unproductive_attempts == 0
        assert task.stage == Stage.IMPL

    def test_stage_regress_preserves_a_nonzero_counter(self) -> None:
        task = TicketTask(
            ticket_id="GEN-14",
            client="acme",
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
            unproductive_attempts=2,
        )
        _stage_regress(task, Stage.IMPL)
        assert task.unproductive_attempts == 2
        assert task.regress_attempts == 1


# ---------------------------------------------------------------------------
# Tracker-neutral plan approval + Linear-safe plan-of-record resolution
# (dev-queue schema v35; the #968/#1906 follow-up).
# ---------------------------------------------------------------------------


_LINEAR_PROJECT_CONFIG = "tracking:\n  primary:\n    system: linear\n"


def _assert_fetch_not_called(_ticket_id: str, **_kwargs: object) -> str | None:
    msg = (
        "fetch_approved_plan_comment must not be called for a known non-GitHub tracker"
    )
    raise AssertionError(msg)


def _seed_plan_pending(
    tmp_config_dir: Path,
    tmp_path: Path,
    *,
    session_id: str,
    last_result_extra: dict[str, object] | None = None,
) -> None:
    """Persist a PLAN-stage BLOCKED_ON_USER row + its plan_pending_approval
    session under the 'genhealth' client.

    ``last_result_extra`` merges additional sentinel keys into the seeded
    session's ``last_result`` — used by the #2102 fingerprint tests, which need
    a ``plan_draft_fingerprint`` alongside the gate status.
    """
    from cw.config import save_state
    from cw.models import CwState

    _write_client_yaml(tmp_config_dir, tmp_path)
    task = _make_blocked_task(stage=Stage.PLAN, session_id=session_id)
    save_dev_queue(DevQueueStore(tasks=[task]))
    last_result: dict[str, object] = {"status": "plan_pending_approval"}
    last_result.update(last_result_extra or {})
    session = _make_session(session_id=session_id, last_result=last_result)
    save_state(CwState(sessions=[session]))


def _run_revoke_with_concurrent_approval_change(
    monkeypatch: pytest.MonkeyPatch,
    errors: list[BaseException],
) -> tuple[threading.Event, threading.Thread, threading.Thread]:
    """Run revoke_plan_approval while blocked on record_event, then attempt a
    concurrent approval change; return once both threads have joined."""
    from cw.dev_queue import revoke_plan_approval

    event_started = threading.Event()
    release_event = threading.Event()
    approval_change_attempted = threading.Event()
    approval_change_completed = threading.Event()

    def _blocked_event(*_args: object, **_kwargs: object) -> None:
        event_started.set()
        if not release_event.wait(5):
            msg = "test event was not released"
            raise AssertionError(msg)

    def _revoke() -> None:
        try:
            revoke_plan_approval("GEN-500", "genhealth")
        except Exception as exc:  # noqa: BLE001 - surface worker failures
            errors.append(exc)

    def _change_approval() -> None:
        approval_change_attempted.set()
        with _lock():
            changed_store = load_dev_queue()
            changed_task = _find_ticket(changed_store, "GEN-500", "genhealth")
            changed_task.plan_approved_at = datetime(2026, 9, 26, tzinfo=UTC)
            changed_task.plan_approved_fingerprint = "b" * 64
            save_dev_queue(changed_store)
            approval_change_completed.set()

    monkeypatch.setattr("cw.dev_queue.approval.record_event", _blocked_event)
    revoke_thread = threading.Thread(target=_revoke, daemon=True)
    approval_thread = threading.Thread(target=_change_approval, daemon=True)
    revoke_thread.start()
    assert event_started.wait(5)
    approval_thread.start()
    try:
        assert approval_change_attempted.wait(5)
        assert not approval_change_completed.wait(0.1)
    finally:
        release_event.set()
    revoke_thread.join(5)
    approval_thread.join(5)
    return approval_change_completed, revoke_thread, approval_thread


class TestPlanApprovedAtStamp:
    """`cw dev-queue approve` records the approval on the row itself, so the
    plan stage can read it on any tracker (schema v35)."""

    def test_migrate_fills_plan_approved_at_default(self) -> None:
        """migrate_dev_queue fills plan_approved_at=None (v35)."""
        raw: dict[str, object] = {
            "schema_version": 34,
            "tasks": [
                {
                    "ticket_id": "GEN-35",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["plan_approved_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_preserves_plan_approved_at_idempotently(self) -> None:
        """A recorded approval survives a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 35,
            "tasks": [
                {
                    "ticket_id": "GEN-35",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "plan_approved_at": "2026-09-04T00:00:00+00:00",
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["plan_approved_at"] == "2026-09-04T00:00:00+00:00"

    def test_model_default_is_none_and_round_trips(self) -> None:
        task = _make_blocked_task(stage=Stage.PLAN)
        assert task.plan_approved_at is None
        stamped = datetime(2026, 9, 4, tzinfo=UTC)
        task.plan_approved_at = stamped
        restored = TicketTask.model_validate_json(task.model_dump_json())
        assert restored.plan_approved_at == stamped

    @freeze_time("2026-09-04 12:00:00")
    def test_approve_requeue_branch_stamps_plan_approved_at(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The #968 same-stage re-park still records the operator's approval:
        that is exactly the round the re-dispatched plan stage must see it."""
        from cw.dev_queue import approve_ticket

        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-stamp1")

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.plan_approved_at == datetime(2026, 9, 4, 12, 0, 0, tzinfo=UTC)

    def test_approve_advance_branch_stamps_plan_approved_at(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_ticket

        stub_fetch_plan(
            monkeypatch,
            plan_body(),
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-stamp2")

        result = approve_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "impl"
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_at is not None

    def test_approve_review_stage_does_not_stamp(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Only the PLAN gate is a plan approval; a REVIEW approve leaves the
        field alone."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-stamp3")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-stamp3",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        approve_ticket("GEN-500", "genhealth")

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_at is None


class TestAdvisoryNoteMigration:
    """`advisory_note` is a persisted TicketTask field, so schema v37 carries
    a backfill for rows written before it existed (#1762)."""

    def test_migrate_fills_advisory_note_default(self) -> None:
        """migrate_dev_queue fills advisory_note=None on a v36 row (v37)."""
        raw: dict[str, object] = {
            "schema_version": 36,
            "tasks": [
                {
                    "ticket_id": "GEN-37",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["advisory_note"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_preserves_advisory_note_idempotently(self) -> None:
        """A recorded advisory_note survives a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 37,
            "tasks": [
                {
                    "ticket_id": "GEN-37",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "advisory_note": "?session_mismatch",
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["advisory_note"] == "?session_mismatch"

    def test_load_dev_queue_migrates_v36_file_without_advisory_note(
        self, tmp_config_dir: Path
    ) -> None:
        """A v36 store on disk without the key loads as v37 with None."""
        from cw.config import dev_queue_file

        v36_data: dict[str, Any] = {
            "schema_version": 36,
            "tasks": [
                {
                    "ticket_id": "GEN-37",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                }
            ],
        }
        assert "advisory_note" not in v36_data["tasks"][0]
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v36_data))

        store = load_dev_queue()

        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION == 71
        assert store.tasks[0].advisory_note is None


class TestUsageLimitActMigration:
    """`usage_limit_act` is the mid-turn usage-limit act's persisted intent, so
    schema v41 carries a backfill for rows written before it existed (#2324)."""

    _INTENT: ClassVar[dict[str, object]] = {
        "session_id": "sess-1",
        "branch": "auto",
        "started_at": "2026-09-24T01:00:00+00:00",
        "reset_at": None,
        "until": "2026-09-24T01:30:00+00:00",
    }

    def test_migrate_fills_usage_limit_act_default(self) -> None:
        """migrate_dev_queue fills usage_limit_act=None on a v39 row (v41)."""
        raw: dict[str, object] = {
            "schema_version": 39,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["usage_limit_act"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_preserves_usage_limit_act_idempotently(self) -> None:
        """An intent already on the row survives a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 40,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "usage_limit_act": dict(self._INTENT),
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["usage_limit_act"] == self._INTENT

    def test_load_dev_queue_migrates_v39_file_without_usage_limit_act(
        self, tmp_config_dir: Path
    ) -> None:
        """A v39 store on disk without the key loads as v41 with None."""
        from cw.config import dev_queue_file

        v39_data = {
            "schema_version": 39,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "priority": 0,
                    "status": "running",
                    "session_id": "sess-1",
                }
            ],
        }
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v39_data))

        store = load_dev_queue()

        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION == 71
        assert store.tasks[0].usage_limit_act is None

    def test_v39_row_with_codex_orphan_link_migrates_to_v41(
        self, tmp_config_dir: Path
    ) -> None:
        """A v39 row already carrying #2307's codex-orphan link, and no
        usage_limit_act key, gains usage_limit_act=None at v41 and keeps the
        link exactly as written."""
        from cw.config import dev_queue_file

        v39_data: dict[str, Any] = {
            "schema_version": 39,
            "tasks": [
                {
                    "ticket_id": "GEN-40",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "disposition": "codex_review_orphaned_at_boot",
                    "codex_orphan_session_id": "sess-orphan",
                    "codex_orphan_rescan_next_eligible_at": "2026-01-01T00:00:00Z",
                }
            ],
        }
        assert "usage_limit_act" not in v39_data["tasks"][0]

        migrated = migrate_dev_queue(json.loads(json.dumps(v39_data)))
        task_raw = migrated["tasks"][0]
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        assert task_raw["usage_limit_act"] is None
        assert task_raw["codex_orphan_session_id"] == "sess-orphan"
        assert task_raw["codex_orphan_rescan_next_eligible_at"] == (
            "2026-01-01T00:00:00Z"
        )

        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v39_data))
        store = load_dev_queue()
        task = store.tasks[0]
        assert store.schema_version == 71
        assert task.usage_limit_act is None
        assert task.codex_orphan_session_id == "sess-orphan"
        assert task.codex_orphan_rescan_next_eligible_at == datetime(
            2026, 1, 1, tzinfo=UTC
        )

    def test_usage_limit_act_round_trips_through_the_store(
        self, tmp_config_dir: Path
    ) -> None:
        intent = UsageLimitAct.model_validate(self._INTENT)
        task = TicketTask(
            ticket_id="GEN-39",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-1",
            usage_limit_act=intent,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        loaded = load_dev_queue().tasks[0].usage_limit_act

        assert loaded == intent
        assert loaded is not None
        assert loaded.audited_at is None
        assert loaded.escalated_at is None

    def test_usage_limit_act_escalated_at_round_trips_through_the_store(
        self, tmp_config_dir: Path
    ) -> None:
        """#3397: the stalled-act page's dedup latch persists with the intent."""
        escalated_at = datetime(2026, 9, 24, 1, 15, tzinfo=UTC)
        intent = UsageLimitAct.model_validate(
            {**self._INTENT, "escalated_at": escalated_at.isoformat()}
        )
        task = TicketTask(
            ticket_id="GEN-39",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-1",
            usage_limit_act=intent,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        loaded = load_dev_queue().tasks[0].usage_limit_act

        assert loaded == intent
        assert loaded is not None
        assert loaded.escalated_at == escalated_at

    def test_usage_limit_act_without_escalated_at_key_loads_as_none(
        self, tmp_config_dir: Path
    ) -> None:
        """An act persisted before #3397 has no key and loads unescalated."""
        from cw.config import dev_queue_file

        raw = {
            "schema_version": DEV_QUEUE_SCHEMA_VERSION,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "status": "running",
                    "session_id": "sess-1",
                    "usage_limit_act": dict(self._INTENT),
                }
            ],
        }
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(raw))

        loaded = load_dev_queue().tasks[0].usage_limit_act

        assert loaded is not None
        assert loaded.escalated_at is None


class TestCodexOrphanLinkMigration:
    """Schema v39 (#2307) adds the live-writer codex-orphan park's session link
    and rescan backoff. A row written by v38 loads with both unset, so the
    reconcile-tick re-evaluation sweep never selects it and it behaves exactly
    as it did before the upgrade."""

    def test_migrate_fills_codex_orphan_link_defaults(self) -> None:
        raw: dict[str, object] = {
            "schema_version": 38,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "disposition": "codex_review_orphaned_at_boot",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        task_raw = migrated["tasks"][0]
        assert task_raw["codex_orphan_session_id"] is None
        assert task_raw["codex_orphan_rescan_next_eligible_at"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_preserves_a_recorded_link_idempotently(self) -> None:
        raw: dict[str, object] = {
            "schema_version": 39,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "codex_orphan_session_id": "sess-orphan",
                    "codex_orphan_rescan_next_eligible_at": "2026-01-01T00:00:00Z",
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        task_raw = twice["tasks"][0]
        assert task_raw["codex_orphan_session_id"] == "sess-orphan"
        assert task_raw["codex_orphan_rescan_next_eligible_at"] == (
            "2026-01-01T00:00:00Z"
        )

    def test_load_dev_queue_migrates_v38_file_without_the_link(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.config import dev_queue_file

        v38_data = {
            "schema_version": 38,
            "tasks": [
                {
                    "ticket_id": "GEN-39",
                    "client": "test-client",
                    "priority": 0,
                    "status": "blocked_on_user",
                    "disposition": "codex_review_orphaned_at_boot",
                }
            ],
        }
        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v38_data))

        store = load_dev_queue()

        assert store.schema_version == DEV_QUEUE_SCHEMA_VERSION == 71
        assert store.tasks[0].codex_orphan_session_id is None
        assert store.tasks[0].codex_orphan_rescan_next_eligible_at is None


class TestV59TotalTokens:
    """Schema v59 (#3063) adds ``TicketTask.total_tokens``: a nullable field,
    so no migration filler."""

    _V58_ROW: ClassVar[dict[str, object]] = {
        "ticket_id": "GEN-3063",
        "client": "test-client",
        "priority": 0,
        "status": "running",
        "attempts": 1,
    }

    def test_v58_row_loads_with_total_tokens_none(self) -> None:
        from cw.config import dev_queue_file

        v58_data: dict[str, Any] = {
            "schema_version": 58,
            "tasks": [dict(self._V58_ROW)],
        }

        migrated = migrate_dev_queue(json.loads(json.dumps(v58_data)))
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        assert "total_tokens" not in migrated["tasks"][0]

        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v58_data))
        store = load_dev_queue()
        assert store.schema_version == 71
        assert store.tasks[0].total_tokens is None

    def test_total_tokens_round_trips_through_save_and_load(self) -> None:
        task = TicketTask.model_validate({**self._V58_ROW, "total_tokens": 1234})
        save_dev_queue(DevQueueStore(tasks=[task]))

        assert load_dev_queue().tasks[0].total_tokens == 1234


class TestV58LaunchMarker:
    """Schema v58 (#2615) adds ``TicketTask.launch_marker``: the claiming
    dispatcher's pid and start time, set at the RUNNING claim and cleared on
    every status transition. A nullable field, so no migration filler."""

    _V57_ROW: ClassVar[dict[str, object]] = {
        "ticket_id": "GEN-2615",
        "client": "test-client",
        "priority": 0,
        "status": "running",
        "attempts": 1,
    }

    def test_v57_row_migrates_with_no_filler_and_loads_none(self) -> None:
        from cw.config import dev_queue_file

        v57_data: dict[str, Any] = {
            "schema_version": 57,
            "tasks": [dict(self._V57_ROW)],
        }

        migrated = migrate_dev_queue(json.loads(json.dumps(v57_data)))
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        assert "launch_marker" not in migrated["tasks"][0]

        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(v57_data))
        store = load_dev_queue()
        assert store.schema_version == 71
        assert store.tasks[0].launch_marker is None

    def test_marker_round_trips_through_save_and_load(self) -> None:
        from cw.models import LaunchMarker

        marker = LaunchMarker(pid=4242, start_time_ns=1_700_000_000_000_000_000)
        task = TicketTask.model_validate({**self._V57_ROW, "launch_marker": marker})
        save_dev_queue(DevQueueStore(tasks=[task]))

        assert load_dev_queue().tasks[0].launch_marker == marker

    @pytest.mark.parametrize(
        "new_status",
        [
            QueueItemStatus.PENDING,
            QueueItemStatus.BLOCKED_ON_USER,
            QueueItemStatus.COMPLETED,
            QueueItemStatus.CANCELLED,
        ],
    )
    def test_transition_clears_marker(self, new_status: QueueItemStatus) -> None:
        from cw.models import LaunchMarker

        task = TicketTask.model_validate(
            {
                **self._V57_ROW,
                "launch_marker": LaunchMarker(pid=4242, start_time_ns=1),
            }
        )

        transition_task_status(task, new_status)

        assert task.launch_marker is None


class TestPlanApprovedFingerprintStamp:
    """`plan_approved_at` alone is a durable no-op check: it says an approval
    happened, never which draft it was given for. Schema v36 binds it to the
    approved draft's content fingerprint (#2102)."""

    def test_revoke_plan_approval_clears_both_row_fields(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Resolutions revision revokes durable row evidence under the queue lock."""
        from cw.dev_queue import revoke_plan_approval
        from cw.events import read_events

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-revoke")
        task = load_dev_queue().tasks[0]
        task.plan_approved_at = datetime(2026, 9, 25, tzinfo=UTC)
        task.plan_approved_fingerprint = "a" * 64
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = revoke_plan_approval(
            "GEN-500",
            "genhealth",
            resolutions_source="comment:123",
            reason="new_preflight_resolutions",
        )

        assert result["cleared"] is True
        revoked = load_dev_queue().tasks[0]
        assert revoked.plan_approved_at is None
        assert revoked.plan_approved_fingerprint is None
        audit = read_events(event_types=[OrchestratorEventType.PLAN_APPROVAL_REVOKED])
        assert len(audit) == 1
        payload = audit[0].payload
        assert payload == {
            "ticket_id": "GEN-500",
            "client": "genhealth",
            "previous_fingerprint": "a" * 64,
            "revoked_at": payload["revoked_at"],
            "initiating_service": "cw dev-queue revoke-plan-approval",
            "resolutions_source": "comment:123",
            "reason": "new_preflight_resolutions",
        }
        assert isinstance(payload["revoked_at"], str)
        assert datetime.fromisoformat(payload["revoked_at"])
        assert audit[0].created_at is not None

    def test_revoke_plan_approval_event_failure_raises_without_mutation(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Event-first ordering: a failed audit write mutates nothing (#2394)."""
        from cw.dev_queue import revoke_plan_approval

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-revoke-evt-fail")
        task = load_dev_queue().tasks[0]
        task.plan_approved_at = datetime(2026, 9, 25, tzinfo=UTC)
        task.plan_approved_fingerprint = "a" * 64
        save_dev_queue(DevQueueStore(tasks=[task]))
        before = load_dev_queue().model_dump()

        def _raise_event(*_args: object, **_kwargs: object) -> None:
            msg = "event inbox unavailable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.approval.record_event", _raise_event)

        with pytest.raises(OSError, match="event inbox unavailable"):
            revoke_plan_approval("GEN-500", "genhealth")

        assert load_dev_queue().model_dump() == before

    def test_revoke_plan_approval_serializes_approval_change_during_audit_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An approval change waits until the revocation audit is recorded."""
        _seed_plan_pending(
            tmp_config_dir, tmp_path, session_id="sess-revoke-contention"
        )
        task = load_dev_queue().tasks[0]
        task.plan_approved_at = datetime(2026, 9, 25, tzinfo=UTC)
        task.plan_approved_fingerprint = "a" * 64
        save_dev_queue(DevQueueStore(tasks=[task]))

        errors: list[BaseException] = []
        approval_change_completed, revoke_thread, approval_thread = (
            _run_revoke_with_concurrent_approval_change(monkeypatch, errors)
        )

        assert not errors
        assert not revoke_thread.is_alive()
        assert not approval_thread.is_alive()
        assert approval_change_completed.is_set()
        changed = load_dev_queue().tasks[0]
        assert changed.plan_approved_fingerprint == "b" * 64

    def test_revoke_plan_approval_save_failure_raises_with_event_recorded(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A save failure after the event lands still leaves a truthful audit
        trail: the event stands, and an ERROR log names the ticket (#2394)."""
        from cw.dev_queue import revoke_plan_approval
        from cw.events import read_events

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-revoke-sav-fail")
        task = load_dev_queue().tasks[0]
        task.plan_approved_at = datetime(2026, 9, 25, tzinfo=UTC)
        task.plan_approved_fingerprint = "a" * 64
        save_dev_queue(DevQueueStore(tasks=[task]))

        def _raise_save(*_args: object, **_kwargs: object) -> None:
            msg = "queue file unwritable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dev_queue.approval.save_dev_queue", _raise_save)

        with (
            caplog.at_level("ERROR"),
            pytest.raises(OSError, match="queue file unwritable"),
        ):
            revoke_plan_approval("GEN-500", "genhealth")

        audit = read_events(event_types=[OrchestratorEventType.PLAN_APPROVAL_REVOKED])
        assert len(audit) == 1
        assert any("GEN-500" in record.message for record in caplog.records)

    def test_migrate_fills_plan_approved_fingerprint_default(self) -> None:
        """migrate_dev_queue fills plan_approved_fingerprint=None (v36)."""
        raw: dict[str, object] = {
            "schema_version": 35,
            "tasks": [
                {
                    "ticket_id": "GEN-36",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                }
            ],
        }
        migrated = migrate_dev_queue(raw)
        assert migrated["tasks"][0]["plan_approved_fingerprint"] is None
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71

    def test_migrate_preserves_plan_approved_fingerprint_idempotently(self) -> None:
        """A recorded fingerprint survives a second migration pass."""
        raw: dict[str, object] = {
            "schema_version": 36,
            "tasks": [
                {
                    "ticket_id": "GEN-36",
                    "client": "test-client",
                    "priority": 0,
                    "status": "pending",
                    "plan_approved_fingerprint": "a" * 64,
                }
            ],
        }
        twice = migrate_dev_queue(migrate_dev_queue(raw))
        assert twice["tasks"][0]["plan_approved_fingerprint"] == "a" * 64

    def test_migrate_v47_row_gets_no_review_approval_and_restamps_v48(
        self, tmp_config_dir: Path
    ) -> None:
        """#2767 (A17): a v47 store re-stamps to v48 with no filler; the three
        nullable review-approval fields load as None, and a recorded approval
        survives a second migration unchanged."""
        from cw.config import dev_queue_file

        def _v47(**extra: object) -> dict[str, object]:
            row: dict[str, object] = {
                "ticket_id": "GEN-48",
                "client": "test-client",
                "priority": 0,
                "status": "pending",
                **extra,
            }
            return {"schema_version": 47, "tasks": [row]}

        migrated = migrate_dev_queue(_v47())
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        review_keys = ("review_approved_at", "review_approver_kind")
        for key in (*review_keys, "review_approved_sha"):
            assert key not in migrated["tasks"][0]

        dev_queue_file().parent.mkdir(parents=True, exist_ok=True)
        dev_queue_file().write_text(json.dumps(_v47()))
        loaded = load_dev_queue().tasks[0]
        _assert_no_review_record(loaded)

        record = {
            "review_approved_at": "2026-10-25T00:00:00+00:00",
            "review_approver_kind": "recipe",
            "review_approved_sha": _REVIEWED_SHA,
        }
        twice = migrate_dev_queue(migrate_dev_queue(_v47(**record)))
        assert {key: twice["tasks"][0][key] for key in record} == record

    def test_model_default_is_none_and_round_trips(self) -> None:
        task = _make_blocked_task(stage=Stage.PLAN)
        assert task.plan_approved_fingerprint is None
        task.plan_approved_fingerprint = "b" * 64
        restored = TicketTask.model_validate_json(task.model_dump_json())
        assert restored.plan_approved_fingerprint == "b" * 64

    def test_approve_stamps_plan_approved_fingerprint_from_last_result(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sentinel's plan_draft_fingerprint is what the row records — it
        names the exact draft the operator saw."""
        from cw.dev_queue import approve_ticket

        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _seed_plan_pending(
            tmp_config_dir,
            tmp_path,
            session_id="sess-fp1",
            last_result_extra={"plan_draft_fingerprint": "c" * 64},
        )

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_approved_fingerprint"] == "c" * 64
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_fingerprint == "c" * 64

    def test_approve_stamps_null_fingerprint_when_sentinel_omits_it(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A legacy producer that emits no fingerprint stamps None — the row
        records the absence rather than inventing a value."""
        from cw.dev_queue import approve_ticket

        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-fp2")

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_approved_fingerprint"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_at is not None
        assert t.plan_approved_fingerprint is None

    def test_approve_stamps_null_fingerprint_when_sentinel_value_is_malformed(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#2382: a 62-character digest persisted before the schema validator
        shipped is recorded absence, never a binding — and the warning names
        the length, not the untrusted value."""
        from cw.dev_queue import approve_ticket

        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _seed_plan_pending(
            tmp_config_dir,
            tmp_path,
            session_id="sess-fp-bad",
            last_result_extra={"plan_draft_fingerprint": "c" * 62},
        )

        with caplog.at_level(logging.WARNING, logger="cw.dev_queue.approval"):
            result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_approved_fingerprint"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_at is not None
        assert t.plan_approved_fingerprint is None
        assert "got 62 characters" in caplog.text
        assert "c" * 62 not in caplog.text

    def test_approve_review_stage_never_stamps_fingerprint(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Mirrors the plan_approved_at REVIEW-stage-no-stamp rule: a review
        approve is not a plan approval, whatever the sentinel carries."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-fp3")
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-fp3",
            last_result={
                "status": "review_pending_approval",
                "plan_draft_fingerprint": "d" * 64,
            },
        )
        save_state(CwState(sessions=[session]))

        approve_ticket("GEN-500", "genhealth")

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_fingerprint is None

    def test_review_approval_returns_none_not_the_rows_stored_fingerprint(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The returned key reports what THIS call stamped. A REVIEW approve
        stamps nothing, so echoing the row's older plan fingerprint would report
        an approval this call never gave."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(stage=Stage.REVIEW, session_id="sess-fp6")
        task.plan_approved_fingerprint = "e" * 64
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_session(
            session_id="sess-fp6",
            last_result={"status": "review_pending_approval"},
        )
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_approved_fingerprint"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_fingerprint == "e" * 64

    def test_signoff_clear_returns_none_not_the_rows_stored_fingerprint(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Same rule on the signoff arm, which never reaches the plan-stamp
        branch at all -- and the stored value stays untouched."""
        from cw.dev_queue import approve_ticket

        _write_client_yaml(tmp_config_dir, tmp_path)
        task = _make_blocked_task(
            stage=Stage.REVIEW,
            session_id=None,
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
        )
        task.plan_approved_fingerprint = "e" * 64
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_approved_fingerprint"] is None
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_fingerprint == "e" * 64

    def test_approve_reads_fingerprint_persisted_by_the_result_door(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end over the real persistence path: the sentinel lands on the
        session through `emit_result_on` — the same `AutoDevResult.model_dump`
        the Stop hook and executor use — so a serialization change that dropped
        the field fails here, where a hand-injected dict would still pass."""
        from cw.config import save_state
        from cw.dev_queue import approve_ticket
        from cw.models import CwState, LastResultSource
        from cw.result import emit_result_on
        from tests._shared.session_seeding import _plan_pending_payload

        fingerprint = "f" * 64
        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _write_client_yaml(tmp_config_dir, tmp_path)
        save_dev_queue(
            DevQueueStore(
                tasks=[_make_blocked_task(stage=Stage.PLAN, session_id="sess-fp5")]
            )
        )

        payload = _plan_pending_payload()
        payload["schema_version"] = 8
        payload["ticket_id"] = "GEN-500"
        payload["plan_draft_fingerprint"] = fingerprint
        session = _make_session(session_id="sess-fp5", last_result=None)
        outcome = emit_result_on(
            session, payload, source=LastResultSource.STOP_HOOK_HARVEST
        )
        assert not outcome.refused
        save_state(CwState(sessions=[session]))

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_approved_fingerprint"] == fingerprint
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.plan_approved_fingerprint == fingerprint

    def test_same_stage_requeue_preserves_plan_approved_fingerprint(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The #968 same-stage re-park keeps the fingerprint alongside the
        timestamp — an approved draft re-parked for ambiguities is still the
        same approved draft."""
        from cw.dev_queue import approve_ticket

        stub_fetch_plan(
            monkeypatch,
            None,
            target="cw.dev_queue.lifecycle.fetch_approved_plan_comment",
        )
        _seed_plan_pending(
            tmp_config_dir,
            tmp_path,
            session_id="sess-fp4",
            last_result_extra={"plan_draft_fingerprint": "e" * 64},
        )

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-500")
        assert t.status == QueueItemStatus.PENDING
        assert t.plan_approved_fingerprint == "e" * 64


class TestPlanIsReviewedScopesFetchToClientRepo:
    """`_plan_is_reviewed` runs the tracker read in the client's repo (#2884)."""

    def _record_fetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> list[tuple[str, Path | None]]:
        seen: list[tuple[str, Path | None]] = []

        def _fake_fetch(ticket_id: str, *, cwd: Path | None = None) -> str:
            seen.append((ticket_id, cwd))
            return plan_body()

        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment", _fake_fetch
        )
        return seen

    def test_client_cfg_passes_git_dir_as_cwd(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.config import get_client
        from cw.dev_queue.lifecycle import _plan_is_reviewed
        from cw.worktree import _git_dir

        _write_client_yaml(tmp_config_dir, tmp_path)
        repo_path = tmp_path / "client-repo"
        repo_path.mkdir()
        client_cfg = get_client("genhealth").model_copy(update={"repo_path": repo_path})
        seen = self._record_fetch(monkeypatch)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-rev-cwd")

        assert _plan_is_reviewed(task, client_cfg) is True
        assert seen == [("GEN-500", _git_dir(client_cfg))]
        assert seen[0][1] == repo_path

    def test_no_client_cfg_keeps_ambient_cwd(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue.lifecycle import _plan_is_reviewed

        seen = self._record_fetch(monkeypatch)
        task = _make_blocked_task(stage=Stage.PLAN, session_id="sess-rev-none")

        assert _plan_is_reviewed(task, None) is True
        assert seen == [("GEN-500", None)]


class TestPlanIsReviewedTrackerAware:
    """`_plan_is_reviewed` never asks GitHub about a Linear-tracked ticket, and
    resolves the real branch-derived worktree for dispatch-driven rows whose
    ``worktree_path`` is never stamped."""

    def _write_wt_plan(self, wt: Path, body: str) -> None:
        (wt / ".cw").mkdir(parents=True, exist_ok=True)
        (wt / ".cw" / "plan.md").write_text(body, encoding="utf-8")

    def _point_lifecycle_at(
        self,
        monkeypatch: pytest.MonkeyPatch,
        wt: Path,
        *,
        checked_out: str | None = "dev/GEN-500",
    ) -> None:
        patch_worktree(monkeypatch, "worktree_path_for", lambda _client, _branch: wt)
        patch_worktree(monkeypatch, "read_branch", lambda _wt: checked_out)

    def test_linear_tracker_skips_fetch_and_reads_branch_worktree(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Linear client, reviewed plan on disk in the branch worktree, no
        worktree_path on the row: approve advances without a gh call."""
        from cw.dev_queue import approve_ticket

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-lin1")
        _write_project_config_yaml(tmp_path / "ws", _LINEAR_PROJECT_CONFIG)
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment",
            _assert_fetch_not_called,
        )
        wt = tmp_path / "wt-lin1"
        self._write_wt_plan(wt, plan_body())
        self._point_lifecycle_at(monkeypatch, wt)

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is False
        assert result["to_stage"] == "impl"

    def test_linear_tracker_unreviewed_worktree_plan_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The markers Step 1f writes after the gate are still required: a
        marker-less plan.md re-queues at plan stage (#968), gh untouched."""
        from cw.dev_queue import approve_ticket

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-lin2")
        _write_project_config_yaml(tmp_path / "ws", _LINEAR_PROJECT_CONFIG)
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment",
            _assert_fetch_not_called,
        )
        wt = tmp_path / "wt-lin2"
        self._write_wt_plan(wt, plan_body(soundness=False))
        self._point_lifecycle_at(monkeypatch, wt)

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True

    def test_linear_tracker_foreign_branch_worktree_is_not_trusted(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A worktree checked out on another branch must not lend its plan."""
        from cw.dev_queue import approve_ticket

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-lin3")
        _write_project_config_yaml(tmp_path / "ws", _LINEAR_PROJECT_CONFIG)
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment",
            _assert_fetch_not_called,
        )
        wt = tmp_path / "wt-lin3"
        self._write_wt_plan(wt, plan_body())
        self._point_lifecycle_at(monkeypatch, wt, checked_out="dev/OTHER-1")

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True

    def test_linear_tracker_missing_worktree_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_ticket

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-lin4")
        _write_project_config_yaml(tmp_path / "ws", _LINEAR_PROJECT_CONFIG)
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment",
            _assert_fetch_not_called,
        )
        self._point_lifecycle_at(monkeypatch, tmp_path / "no-such-wt")

        result = approve_ticket("GEN-500", "genhealth")

        assert result["plan_requeued"] is True

    def test_github_tracker_still_fetches_first(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: a positively-GitHub tracker keeps the tracker-first
        order -- the fetch is consulted and wins over a stale local file."""
        from cw.dev_queue import approve_ticket

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-gh1")
        _write_project_config_yaml(
            tmp_path / "ws", "tracking:\n  primary:\n    system: github-issues\n"
        )
        calls: list[str] = []

        def _fetch(ticket_id: str, **_k: object) -> str | None:
            calls.append(ticket_id)
            return plan_body()

        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment", _fetch
        )
        wt = tmp_path / "wt-gh1"
        self._write_wt_plan(wt, plan_body(spec=False))
        self._point_lifecycle_at(monkeypatch, wt)

        result = approve_ticket("GEN-500", "genhealth")

        assert calls == ["GEN-500"]
        assert result["to_stage"] == "impl"

    def test_explicit_worktree_path_wins_over_branch_derivation(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stamped task.worktree_path is honored without touching the
        branch-derived lookup (USER-origin rows, existing fixtures)."""
        from cw.dev_queue import approve_ticket

        _seed_plan_pending(tmp_config_dir, tmp_path, session_id="sess-wt1")
        _write_project_config_yaml(tmp_path / "ws", _LINEAR_PROJECT_CONFIG)
        monkeypatch.setattr(
            "cw.dev_queue.lifecycle.fetch_approved_plan_comment",
            _assert_fetch_not_called,
        )

        def _boom(_client: object, _branch: object) -> Path:
            msg = "worktree_path_for must not run when worktree_path is stamped"
            raise AssertionError(msg)

        patch_worktree(monkeypatch, "worktree_path_for", _boom)
        store = load_dev_queue()
        store.tasks[0].worktree_path = tmp_path / "wt-explicit"
        self._write_wt_plan(store.tasks[0].worktree_path, plan_body())
        save_dev_queue(store)

        result = approve_ticket("GEN-500", "genhealth")

        assert result["to_stage"] == "impl"

    def test_local_plan_body_without_client_cfg_needs_worktree_path(
        self, tmp_path: Path
    ) -> None:
        """No client config and no stamped worktree_path -> no local plan;
        with worktree_path stamped the file is read directly."""
        from cw.dev_queue import _local_plan_body

        task = _make_blocked_task(stage=Stage.PLAN)
        assert _local_plan_body(task, None) is None

        task.worktree_path = tmp_path / "wt-nocfg"
        self._write_wt_plan(task.worktree_path, "# plan\n")
        assert _local_plan_body(task, None) == "# plan\n"

    def test_local_plan_body_read_error_degrades_to_none(self, tmp_path: Path) -> None:
        """`.cw/plan.md` being a directory (IsADirectoryError) -> None."""
        from cw.dev_queue import _local_plan_body

        task = _make_blocked_task(stage=Stage.PLAN)
        task.worktree_path = tmp_path / "wt-dir"
        (task.worktree_path / ".cw" / "plan.md").mkdir(parents=True)
        assert _local_plan_body(task, None) is None

    def test_tracker_allows_github_fetch_polarity(self, tmp_path: Path) -> None:
        from cw.dev_queue import _tracker_allows_github_fetch

        ws = tmp_path / "ws-polarity"
        ws.mkdir()
        cfg = ClientConfig(name="c", workspace_path=ws)
        assert _tracker_allows_github_fetch(None) is True
        assert _tracker_allows_github_fetch(cfg) is True  # unresolvable
        _write_project_config_yaml(ws, _LINEAR_PROJECT_CONFIG)
        assert _tracker_allows_github_fetch(cfg) is False
        _write_project_config_yaml(
            ws, "tracking:\n  primary:\n    system: github-issues\n"
        )
        assert _tracker_allows_github_fetch(cfg) is True


class TestSessionAttentionState:
    """The ATTENTION cell's dead-session state (#2153)."""

    @staticmethod
    def _paged_session(**overrides: object) -> Session:
        from cw.models import LivenessBucket

        kwargs: dict[str, object] = {
            "id": "dead-1",
            "liveness_bucket": LivenessBucket.STALE_45M,
            "liveness_attention_evidence_key": "session_unresponsive|none|running",
            **overrides,
        }
        return _make_daemon_session(**kwargs)

    @staticmethod
    def _task() -> TicketTask:
        return _make_ticket_task(status=QueueItemStatus.RUNNING, session_id="dead-1")

    def test_constant_fits_attention_column(self) -> None:
        from cw.dev_queue import DEAD_SESSION_PAGED_STATE

        assert DEAD_SESSION_PAGED_STATE == "dead_session_paged"
        assert len(DEAD_SESSION_PAGED_STATE) == 18

    @pytest.mark.parametrize("status", ["active", "idle"])
    def test_paged_live_session_is_dead_session_paged(self, status: str) -> None:
        from cw.dev_queue import DEAD_SESSION_PAGED_STATE, session_attention_state

        session = self._paged_session(status=status)

        assert session_attention_state(self._task(), session) == (
            DEAD_SESSION_PAGED_STATE
        )

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param({"id": "other-session"}, id="session-id-mismatch"),
            pytest.param({"status": "completed"}, id="completed"),
            pytest.param({"liveness_bucket": "stale_30m"}, id="stale-30m"),
            pytest.param({"liveness_attention_evidence_key": None}, id="no-key"),
        ],
    )
    def test_each_false_conjunct_returns_none(
        self, overrides: dict[str, object]
    ) -> None:
        from cw.dev_queue import session_attention_state

        session = self._paged_session(**overrides)

        assert session_attention_state(self._task(), session) is None

    def test_no_session_returns_none(self) -> None:
        from cw.dev_queue import session_attention_state

        assert session_attention_state(self._task(), None) is None


# ---------------------------------------------------------------------------
# #2692: every library refusal names the command legal from the row's state
# ---------------------------------------------------------------------------

_ACME_APPROVE = "cw dev-queue approve ACM-1 -c acme"
_ACME_REVIEW_RERUN = (
    "Re-run review to produce a current verdict:"
    " `cw dev-queue requeue ACM-1 -c acme --stage review`."
)
# Rows whose plain approve the verb refuses: no plain approve offered. The
# order_* rows sit at a releasable gate behind a higher-priority rule, so
# approve succeeds on them.
_APPROVE_REFUSED_CASES = tuple(
    sorted(
        case_id
        for case_id, case in CASES.items()
        if _ACME_APPROVE not in case.expected and not case_id.startswith("order_")
    )
)


class TestApproveRefusalsNameNextCommand:
    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)

    @staticmethod
    def _refusal(case_id: str) -> str:
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        case = CASES[case_id]
        session = case.session()
        seed_queue([case.task], [session] if session is not None else [])
        with pytest.raises(ApproveGateError) as excinfo:
            approve_ticket("ACM-1", "acme")
        return str(excinfo.value)

    @pytest.mark.parametrize("case_id", _APPROVE_REFUSED_CASES)
    def test_refusal_carries_the_row_suffix(self, case_id: str) -> None:
        from cw.dev_queue.next_commands import refusal_suffix

        msg = self._refusal(case_id)
        case = CASES[case_id]
        if "not in pipeline" in msg:
            assert "`cw dev-queue remove ACM-1 -c acme`" in msg
            return
        suffix = refusal_suffix(case.task, session=case.session())
        assert msg.endswith(suffix)
        assert f"`{case.expected[0]}`" in msg

    @pytest.mark.parametrize(
        "case_id",
        ["rule0_finalize_held_no_session", "rule0_scope_hint_large_no_session"],
    )
    def test_sessionless_human_gate_names_the_labelled_requeue(
        self, case_id: str
    ) -> None:
        from cw.dev_queue.next_commands import refusal_suffix

        msg = self._refusal(case_id)
        assert "session not found" in msg
        assert "human-kept gate" in msg
        assert "operator-only; not for an agent to run" in msg
        assert "cw dev-queue requeue ACM-1 -c acme --stage review" in msg
        assert _ACME_APPROVE not in msg
        assert "Use 'requeue'" not in msg
        assert msg.endswith(refusal_suffix(CASES[case_id].task, session=None))

    def test_ordinary_sessionless_row_keeps_the_requeue_sentence(self) -> None:
        msg = self._refusal("rule10_plain_blocked_no_session")
        assert "Use 'requeue' to re-run the stage." in msg
        assert "Run: `cw dev-queue requeue ACM-1 -c acme`" in msg

    def test_terminal_stage_names_requeue_not_approve(self) -> None:
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        task = make_blocked(stage=Stage.FINALIZE, disposition="approval_gate")
        seed_queue([task], [bound_session_for(task)])
        with pytest.raises(ApproveGateError, match="already at terminal") as excinfo:
            approve_ticket("ACM-1", "acme")
        msg = str(excinfo.value)
        assert "Run: `cw dev-queue requeue ACM-1 -c acme --stage finalize`" in msg
        assert _ACME_APPROVE not in msg

    @pytest.mark.parametrize(
        ("status", "command"),
        [
            (QueueItemStatus.PENDING, "cw dev-queue wait ACM-1 -c acme"),
            (QueueItemStatus.RUNNING, "cw dev-queue wait ACM-1 -c acme"),
            (
                QueueItemStatus.COMPLETED,
                "cw dev-queue requeue ACM-1 -c acme --from-completed",
            ),
        ],
    )
    def test_status_not_approvable(self, status: QueueItemStatus, command: str) -> None:
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        seed_queue([make_task(status=status)])
        with pytest.raises(ApproveGateError, match="expected BLOCKED_ON_USER") as exc:
            approve_ticket("ACM-1", "acme")
        assert f"Run: `{command}`" in str(exc.value)

    def test_stage_not_in_pipeline_names_remove(self) -> None:
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        seed_queue([make_blocked(stage=Stage.HARDEN, disposition="approval_gate")])
        with pytest.raises(ApproveGateError, match="not in pipeline") as excinfo:
            approve_ticket("ACM-1", "acme")
        assert str(excinfo.value).endswith(
            " No approve or `requeue --stage` can act on it until the lane pipeline"
            " includes that stage; fix the lane's pipeline.stages, or run"
            " `cw dev-queue remove ACM-1 -c acme` and re-add the ticket."
            f" {_EXAMPLE_B_LOSS} A plain `requeue` re-runs the current stage."
        )


class TestResolveApproveTerminalRefusal:
    """``resolve --approve`` refuses at a pipeline's last stage (#2760).

    ``record_operator_resolution`` only accepts a plan-stage row, so the
    terminal position here comes from a plan-only pipeline.
    """

    @pytest.fixture(autouse=True)
    def _plan_only_acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)
        write_lane_client(
            "acme", tmp_path / "ws", lanes=("default", "fast"), client_stages=["plan"]
        )
        monkeypatch.setattr("cw.operator_identity.cached_gh_login", lambda: "alice")

    def test_names_the_terminal_stage_and_records_nothing(self) -> None:
        from cw.dev_queue import load_dev_queue, record_operator_resolution
        from cw.exceptions import ApproveGateError

        task = make_blocked(stage=Stage.PLAN, disposition="approval_gate")
        seed_queue(
            [task],
            [bound_session_for(task, last_result={"status": "plan_pending_approval"})],
        )
        with pytest.raises(ApproveGateError, match="already at terminal stage"):
            record_operator_resolution(
                "ACM-1", "acme", "1. Keep it.", approve=True, operator_initiated=True
            )
        (row,) = load_dev_queue().tasks
        assert row.operator_resolutions == []
        assert row.plan_approved_at is None


class TestScopeDriftRefusalsNameNextCommand:
    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)

    @pytest.mark.parametrize(
        ("task", "command"),
        [
            (make_task(status=QueueItemStatus.PENDING), "cw dev-queue wait"),
            (
                make_blocked(stage=Stage.REVIEW, blocked_reason="plan_scope_drift"),
                "cw dev-queue requeue",
            ),
            (make_blocked(stage=Stage.IMPL), "cw dev-queue requeue"),
        ],
        ids=["status", "stage", "reason"],
    )
    def test_gate_refusals_name_the_table_command(
        self, task: TicketTask, command: str
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        seed_queue([task])
        with pytest.raises(ApproveGateError) as excinfo:
            approve_scope_drift_ticket("ACM-1", "acme", ["a.py"])
        assert f"Run: `{command} ACM-1 -c acme" in str(excinfo.value)
        assert "Use plain 'approve'" not in str(excinfo.value)

    def test_no_files_names_the_retry(self) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        seed_queue([make_blocked(stage=Stage.IMPL, blocked_reason="plan_scope_drift")])
        with pytest.raises(ApproveGateError, match="no extra files") as excinfo:
            approve_scope_drift_ticket("ACM-1", "acme", [])
        assert str(excinfo.value).endswith(
            " Retry: `cw dev-queue approve ACM-1 -c acme --scope-drift <paths>`."
        )

    def test_head_unresolved_names_the_retry_with_the_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_scope_drift_ticket
        from cw.exceptions import ApproveGateError

        monkeypatch.setattr(
            "cw.dev_queue.scope_drift.branch_head_sha_on_origin",
            lambda *_a, **_kw: (None, False),
        )
        seed_queue([make_blocked(stage=Stage.IMPL, blocked_reason="plan_scope_drift")])
        with pytest.raises(ApproveGateError, match="could not") as excinfo:
            approve_scope_drift_ticket("ACM-1", "acme", ["b.py", "a.py"])
        assert "Retry once origin/" in str(excinfo.value)
        assert str(excinfo.value).endswith(
            " resolves: `cw dev-queue approve ACM-1 -c acme --scope-drift a.py,b.py`."
        )


class TestMustFixRefusalsNameNextCommand:
    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)

    @pytest.mark.parametrize(
        ("task", "command"),
        [
            (make_task(status=QueueItemStatus.PENDING), "cw dev-queue wait"),
            (
                make_blocked(stage=Stage.IMPL, blocked_reason="plan_scope_drift"),
                "cw dev-queue approve",
            ),
        ],
        ids=["status", "blocked_reason"],
    )
    def test_park_refusals_name_the_table_command(
        self, task: TicketTask, command: str
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        seed_queue([task])
        with pytest.raises(ApproveGateError) as excinfo:
            approve_must_fix_override_ticket("ACM-1", "acme", "why")
        msg = str(excinfo.value)
        assert f"Run: `{command} ACM-1 -c acme" in msg
        assert "Use plain 'approve' or 'requeue'" not in msg

    def test_unresolved_worktree_names_the_review_rerun(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dev_queue import approve_must_fix_override_ticket
        from cw.exceptions import ApproveGateError

        monkeypatch.setattr(
            "cw.dev_queue.must_fix_override.resolve_task_worktree",
            lambda *_a, **_kw: None,
        )
        seed_queue(
            [make_blocked(stage=Stage.REVIEW, blocked_reason="codex_must_fix_findings")]
        )
        with pytest.raises(ApproveGateError, match="could not be resolved") as exc:
            approve_must_fix_override_ticket("ACM-1", "acme", "why")
        msg = str(exc.value)
        assert msg.endswith(f" {_ACME_REVIEW_RERUN}")
        assert "--stage finalize" not in msg
        assert "--override-must-fix" not in msg


class TestMoveAndFindRefusalsNameNextCommand:
    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)

    @pytest.mark.parametrize(
        ("to_lane", "priority", "match"),
        [("fast", None, "Cannot move"), (None, 3, "reprioritize")],
        ids=["move", "reprioritize"],
    )
    def test_non_pending_move_names_the_table_command(
        self, to_lane: str | None, priority: int | None, match: str
    ) -> None:
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneMoveError

        case = CASES["rule9_review_gate"]
        session = bound_session_for(case.task, last_result=case.session_last_result)
        seed_queue([case.task], [session])
        with pytest.raises(LaneMoveError, match=match) as excinfo:
            move_ticket("ACM-1", "acme", to_lane=to_lane, priority=priority)
        msg = str(excinfo.value)
        assert f"Run: `{_ACME_APPROVE}`" in msg
        assert msg.endswith(" Once the row is PENDING again, retry move.")

    def test_move_of_a_human_kept_row_uses_the_operator_only_form(self) -> None:
        from cw.dev_queue import move_ticket
        from cw.exceptions import LaneMoveError

        seed_queue([CASES["rule0_finalize_held_no_session"].task])
        with pytest.raises(LaneMoveError) as excinfo:
            move_ticket("ACM-1", "acme", to_lane="fast")
        msg = str(excinfo.value)
        assert "human-kept gate" in msg
        assert "Run:" not in msg

    def test_move_of_a_missing_row_names_add_and_tasks(self) -> None:
        from cw.dev_queue import move_ticket

        seed_queue([])
        with pytest.raises(CwError, match="No dev-queue task found") as excinfo:
            move_ticket("ACM-9", "acme", to_lane="fast")
        assert str(excinfo.value).endswith(
            " Enqueue it with `cw dev-queue add ACM-9 -c acme`, or list rows with"
            " `cw dev-queue tasks -c acme`."
        )

    def test_find_ticket_no_row_names_add_and_tasks(self) -> None:
        with pytest.raises(CwError, match="No dev-queue task found") as excinfo:
            _find_ticket(DevQueueStore(tasks=[]), "ACM-9", "acme")
        assert str(excinfo.value).endswith(
            " Enqueue it with `cw dev-queue add ACM-9 -c acme`, or list rows with"
            " `cw dev-queue tasks -c acme`."
        )


_EXAMPLE_A_LOSS = (
    "Removing the row discards 5 operator constraints, 2 operator resolutions,"
    " priority 7, attempt counts (attempts 3, unproductive 0, regress 0), stage"
    " high-water impl, plan approval and scope grants; a re-added row starts"
    " fresh."
)
_EXAMPLE_B_LOSS = (
    "Removing the row discards priority 0, attempt counts (attempts 0,"
    " unproductive 0, regress 0), stage high-water unset, plan approval (not"
    " approved); a re-added row starts fresh."
)


def _pending_example_a(stage: Stage, **overrides: object) -> TicketTask:
    """A PENDING row holding the worked-example-A state (#4051)."""
    fields: dict[str, object] = {
        "status": QueueItemStatus.PENDING,
        "stage": stage,
        "stage_high_water": Stage.IMPL,
        "operator_constraints": make_constraints(5),
        "operator_resolutions": make_resolutions([10, 10]),
        "priority": 7,
        "attempts": 3,
        "plan_approved_at": datetime(2026, 10, 1, tzinfo=UTC),
        "session_id": "sess-1",
        "stage_base_ref": "base-ref",
        "review_approved_at": datetime(2026, 10, 2, tzinfo=UTC),
        "review_approved_sha": "a" * 40,
        "must_fix_override": make_override(),
        "disposition": "approval_gate",
        "blocked_reason": "stale",
    }
    fields.update(overrides)
    return make_task(**fields)


class TestRequeueRefusalsNameNextCommand:
    """#2692: requeue's refusals, idempotent PENDING no-op, inferred regress."""

    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake = install_acme_client(tmp_path, monkeypatch)

    @pytest.mark.parametrize(
        ("status", "command"),
        [
            (QueueItemStatus.PENDING, "cw dev-queue wait ACM-1 -c acme"),
            (QueueItemStatus.RUNNING, "cw dev-queue wait ACM-1 -c acme"),
            (
                QueueItemStatus.COMPLETED,
                "cw dev-queue requeue ACM-1 -c acme --from-completed",
            ),
        ],
    )
    def test_state_error_names_the_table_command(
        self, status: QueueItemStatus, command: str
    ) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        seed_queue([make_task(status=status)])
        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER") as exc:
            requeue_ticket("ACM-1", "acme", native_daemon=self.fake)
        assert f"Run: `{command}`" in str(exc.value)

    def test_pending_noop_is_opt_in(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        seed_queue([make_task(status=QueueItemStatus.PENDING)])
        with pytest.raises(RequeueStateError):
            requeue_ticket("ACM-1", "acme", native_daemon=self.fake)
        before = load_dev_queue().model_dump()
        result = requeue_ticket(
            "ACM-1", "acme", native_daemon=self.fake, idempotent_pending=True
        )
        assert result["already_pending"] is True
        assert result["from_stage"] == result["to_stage"] == "plan"
        assert result["regressed"] is False
        assert result["regress_attempts"] == 0
        assert load_dev_queue().model_dump() == before

    def test_pending_noop_with_the_current_stage(self) -> None:
        from cw.dev_queue import precheck_requeue, requeue_ticket

        seed_queue([make_task(status=QueueItemStatus.PENDING, stage=Stage.REVIEW)])
        precheck_requeue(
            "ACM-1", "acme", "review", native_daemon=self.fake, idempotent_pending=True
        )
        result = requeue_ticket(
            "ACM-1", "acme", "review", native_daemon=self.fake, idempotent_pending=True
        )
        assert result["already_pending"] is True

    def test_parked_requeue_reports_not_already_pending(self) -> None:
        from cw.dev_queue import requeue_ticket

        seed_queue([make_blocked(stage=Stage.PLAN)])
        result = requeue_ticket(
            "ACM-1", "acme", native_daemon=self.fake, idempotent_pending=True
        )
        assert result["already_pending"] is False
        assert result["regress_inferred"] is False

    def test_precheck_noop_returns_before_the_live_session_guard(self) -> None:
        from cw.dev_queue import precheck_requeue, requeue_ticket
        from cw.exceptions import RequeueLiveSessionError

        task = make_task(status=QueueItemStatus.PENDING, session_id="sess-live")
        seed_queue([task], [bound_session_for(task, surface_ref="abcd1234")])
        self.fake._live.add("abcd1234")
        precheck_requeue(
            "ACM-1", "acme", native_daemon=self.fake, idempotent_pending=True
        )
        with pytest.raises(RequeueLiveSessionError):
            precheck_requeue("ACM-1", "acme", native_daemon=self.fake)
        # Library semantics: requeue_ticket keeps its guard first.
        with pytest.raises(RequeueLiveSessionError):
            requeue_ticket(
                "ACM-1", "acme", native_daemon=self.fake, idempotent_pending=True
            )

    @pytest.mark.parametrize("call_name", ["precheck", "real"])
    def test_pending_forward_restage_succeeds_in_place(
        self,
        call_name: str,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        from cw.dev_queue import precheck_requeue, requeue_ticket

        events = capture_events("cw.dev_queue.lifecycle")
        seed_queue([_pending_example_a(Stage.IMPL, total_cost_usd=1.5)])
        kwargs: _RestageFlags = {"idempotent_pending": True, "infer_regress": True}
        if call_name == "precheck":
            precheck_requeue(
                "ACM-1", "acme", "review", native_daemon=self.fake, **kwargs
            )
        result = requeue_ticket(
            "ACM-1", "acme", "review", native_daemon=self.fake, **kwargs
        )
        assert result["regressed"] is False
        assert result["already_pending"] is False
        task = load_dev_queue().tasks[0]
        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        assert task.stage_base_ref is None
        assert task.regress_attempts == 0
        assert task.regressed_into_stage is None
        assert task.stage_high_water == Stage.REVIEW
        assert len(task.operator_constraints) == 5
        assert len(task.operator_resolutions) == 2
        assert (task.priority, task.attempts) == (7, 3)
        assert task.unproductive_attempts == 0
        assert task.total_cost_usd == 1.5
        assert task.must_fix_override is None
        assert task.review_approved_at is None
        assert task.review_approved_sha is None
        # PENDING -> PENDING clears the standard latches (not a pure no-op).
        assert task.disposition is None
        assert task.blocked_reason is None
        types = [etype for etype, _payload, _corr in events]
        assert types.count(OrchestratorEventType.TASK_STAGE_CHANGED) == 1
        assert OrchestratorEventType.TASK_TRANSITION not in types
        stage_event = next(
            payload
            for etype, payload, _corr in events
            if etype == OrchestratorEventType.TASK_STAGE_CHANGED
        )
        assert stage_event["direction"] == "advance"

    @pytest.mark.parametrize("target", ["plan", "impl"])
    def test_pending_backward_restage_regresses_in_place(
        self,
        target: str,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        from cw.dev_queue import precheck_requeue, requeue_ticket

        events = capture_events("cw.dev_queue.lifecycle")
        task = _pending_example_a(
            Stage.REVIEW,
            stage_high_water=Stage.REVIEW,
            scope_grants=[make_grant()],
        )
        seed_queue([task])
        kwargs: _RestageFlags = {"idempotent_pending": True, "infer_regress": True}
        precheck_requeue("ACM-1", "acme", target, native_daemon=self.fake, **kwargs)
        result = requeue_ticket(
            "ACM-1", "acme", target, native_daemon=self.fake, **kwargs
        )
        assert result["regressed"] is True
        assert result["regress_inferred"] is True
        row = load_dev_queue().tasks[0]
        assert row.stage.value == target
        assert row.status == QueueItemStatus.PENDING
        assert row.regress_attempts == 1
        assert row.regressed_into_stage == Stage(target)
        assert row.stage_high_water == Stage.REVIEW
        assert len(row.operator_constraints) == 5
        assert len(row.operator_resolutions) == 2
        assert (row.attempts, row.unproductive_attempts) == (3, 0)
        assert row.session_id is None
        assert row.review_approved_at is None
        if target == "plan":
            assert row.plan_approved_at is None
            assert row.scope_grants == []
        else:
            assert row.plan_approved_at is not None
            assert row.scope_grants != []
        types = [etype for etype, _payload, _corr in events]
        assert OrchestratorEventType.TASK_TRANSITION not in types

    def test_pending_restage_to_impl_still_needs_a_plan(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        seed_queue([make_task(status=QueueItemStatus.PENDING, stage=Stage.PLAN)])
        before = load_dev_queue().model_dump()
        with pytest.raises(RequeueStageError, match="no approved plan"):
            requeue_ticket(
                "ACM-1",
                "acme",
                "impl",
                native_daemon=self.fake,
                idempotent_pending=True,
                infer_regress=True,
            )
        assert load_dev_queue().model_dump() == before

    def test_pending_restage_refused_while_session_live(self) -> None:
        from cw.dev_queue import precheck_requeue, requeue_ticket
        from cw.exceptions import RequeueLiveSessionError

        task = make_task(
            status=QueueItemStatus.PENDING, stage=Stage.IMPL, session_id="sess-live"
        )
        seed_queue([task], [bound_session_for(task, surface_ref="abcd1234")])
        self.fake._live.add("abcd1234")
        before = load_dev_queue().model_dump()
        kwargs: _RestageFlags = {"idempotent_pending": True, "infer_regress": True}
        with pytest.raises(RequeueLiveSessionError):
            precheck_requeue(
                "ACM-1", "acme", "review", native_daemon=self.fake, **kwargs
            )
        with pytest.raises(RequeueLiveSessionError):
            requeue_ticket("ACM-1", "acme", "review", native_daemon=self.fake, **kwargs)
        assert load_dev_queue().model_dump() == before

    def test_pending_backward_without_inference_still_needs_regress(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        seed_queue([make_task(status=QueueItemStatus.PENDING, stage=Stage.REVIEW)])
        with pytest.raises(RequeueStageError, match="Use --regress") as excinfo:
            requeue_ticket(
                "ACM-1",
                "acme",
                "plan",
                native_daemon=self.fake,
                idempotent_pending=True,
            )
        assert "remove it and re-add" not in str(excinfo.value)
        assert "cw dev-queue add" not in str(excinfo.value)

    def test_non_parked_non_pending_restage_still_refused(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError, RequeueStateError

        seed_queue([make_task(status=QueueItemStatus.RUNNING, stage=Stage.IMPL)])
        with pytest.raises(RequeueStateError, match="expected BLOCKED_ON_USER"):
            requeue_ticket(
                "ACM-1",
                "acme",
                "review",
                native_daemon=self.fake,
                idempotent_pending=True,
                infer_regress=True,
            )
        with pytest.raises(RequeueStageError, match="Cannot regress") as excinfo:
            requeue_ticket(
                "ACM-1",
                "acme",
                "plan",
                allow_regress=True,
                native_daemon=self.fake,
                idempotent_pending=True,
            )
        assert "expected PENDING, BLOCKED_ON_USER or AWAITING_OPERATOR_SIGNOFF" in str(
            excinfo.value
        )

    def test_pending_regress_at_the_same_stage_has_no_remove_add_sentence(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStateError

        seed_queue([make_task(status=QueueItemStatus.PENDING, stage=Stage.REVIEW)])
        with pytest.raises(RequeueStateError) as excinfo:
            requeue_ticket(
                "ACM-1",
                "acme",
                "review",
                allow_regress=True,
                native_daemon=self.fake,
                idempotent_pending=True,
            )
        assert "remove it and re-add" not in str(excinfo.value)

    def test_backward_stage_without_inference_names_regress(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        seed_queue([make_blocked(stage=Stage.REVIEW)])
        with pytest.raises(RequeueStageError, match="Use --regress") as excinfo:
            requeue_ticket("ACM-1", "acme", "impl", native_daemon=self.fake)
        assert "Run: `cw dev-queue requeue ACM-1 -c acme`" in str(excinfo.value)

    @pytest.mark.parametrize("target", ["plan", "impl"])
    def test_inferred_regress(self, target: str) -> None:
        from cw.dev_queue import requeue_ticket

        seed_queue([make_blocked(stage=Stage.REVIEW)])
        result = requeue_ticket(
            "ACM-1", "acme", target, native_daemon=self.fake, infer_regress=True
        )
        assert result["regressed"] is True
        assert result["regress_inferred"] is True
        assert result["regress_attempts"] == 1
        task = load_dev_queue().tasks[0]
        assert task.stage.value == target
        assert task.status == QueueItemStatus.PENDING

    def test_explicit_regress_is_not_inferred(self) -> None:
        from cw.dev_queue import requeue_ticket

        seed_queue([make_blocked(stage=Stage.REVIEW)])
        result = requeue_ticket(
            "ACM-1",
            "acme",
            "impl",
            allow_regress=True,
            native_daemon=self.fake,
            infer_regress=True,
        )
        assert result["regressed"] is True
        assert result["regress_inferred"] is False

    def test_regress_of_non_parked_row_names_the_table_command(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        seed_queue([make_task(status=QueueItemStatus.COMPLETED, stage=Stage.REVIEW)])
        with pytest.raises(RequeueStageError, match="Cannot regress") as excinfo:
            requeue_ticket(
                "ACM-1", "acme", "plan", allow_regress=True, native_daemon=self.fake
            )
        assert "Run: `cw dev-queue requeue ACM-1 -c acme --from-completed`" in str(
            excinfo.value
        )

    @pytest.mark.parametrize(
        ("stage", "tail"),
        [
            (
                Stage.REVIEW,
                " Name the earlier stage, e.g."
                " `cw dev-queue requeue ACM-1 -c acme --stage impl --regress`"
                " (current stage: 'review').",
            ),
            (Stage.PLAN, " there is no earlier stage than 'plan' to regress to."),
        ],
    )
    def test_regress_without_stage_names_an_example(
        self, stage: Stage, tail: str
    ) -> None:
        from cw.dev_queue import precheck_requeue, requeue_ticket
        from cw.exceptions import RequeueStageError

        seed_queue([make_blocked(stage=stage)])
        prefix = "--regress requires a backward --stage target on a blocked task."
        for call in (requeue_ticket, precheck_requeue):
            with pytest.raises(RequeueStageError) as excinfo:
                call("ACM-1", "acme", allow_regress=True, native_daemon=self.fake)
            assert str(excinfo.value).startswith(prefix)
            assert str(excinfo.value).endswith(tail)

    def test_current_stage_not_in_pipeline(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        seed_queue([make_blocked(stage=Stage.HARDEN)])
        with pytest.raises(RequeueStageError, match="is not in the pipeline") as exc:
            requeue_ticket("ACM-1", "acme", "review", native_daemon=self.fake)
        assert str(exc.value).endswith(
            " No --stage requeue can act on a row whose stage is not in its lane"
            " pipeline; fix the lane's pipeline.stages, or run"
            " `cw dev-queue remove ACM-1 -c acme` and re-add the ticket."
            f" {_EXAMPLE_B_LOSS}"
        )

    def test_current_stage_not_in_pipeline_names_what_removal_discards(self) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        row = _pending_example_a(
            Stage.IMPL, status=QueueItemStatus.BLOCKED_ON_USER
        ).model_copy(update={"stage": Stage.HARDEN})
        seed_queue([row])
        with pytest.raises(RequeueStageError, match="is not in the pipeline") as exc:
            requeue_ticket("ACM-1", "acme", "review", native_daemon=self.fake)
        assert str(exc.value).endswith(
            " No --stage requeue can act on a row whose stage is not in its lane"
            " pipeline; fix the lane's pipeline.stages, or run"
            " `cw dev-queue remove ACM-1 -c acme` and re-add the ticket."
            f" {_EXAMPLE_A_LOSS}"
        )

    def test_target_stage_not_in_pipeline(self, tmp_path: Path) -> None:
        from cw.dev_queue import requeue_ticket
        from cw.exceptions import RequeueStageError

        _write_acme_lane_pipeline(tmp_path, ["impl", "review", "finalize"])
        seed_queue([make_blocked(stage=Stage.REVIEW)])
        with pytest.raises(RequeueStageError, match="is not in the pipeline") as exc:
            requeue_ticket("ACM-1", "acme", "plan", native_daemon=self.fake)
        assert str(exc.value).endswith(
            " Legal stages for this row: impl, review, finalize. Re-run the current"
            " stage with `cw dev-queue requeue ACM-1 -c acme`, or name one of those"
            " stages with `--stage`."
        )

    def test_add_ticket_stage_refusal_is_unchanged(self, tmp_path: Path) -> None:
        from cw.exceptions import RequeueStageError

        _write_acme_lane_pipeline(tmp_path, ["impl", "review", "finalize"])
        with pytest.raises(RequeueStageError) as excinfo:
            add_ticket(make_task(stage=Stage.PLAN))
        assert "Legal stages" not in str(excinfo.value)
        assert "No requeue" not in str(excinfo.value)


def _write_acme_lane_pipeline(tmp_path: Path, stages: list[str]) -> None:
    from tests._clients_yaml import ClientSpec, write_clients_yaml

    write_clients_yaml(
        ClientSpec(
            "acme",
            tmp_path / "ws",
            lanes=[{"name": DEFAULT_LANE, "pipeline": {"stages": stages}}],
        ),
        ensure_workspaces=True,
    )


_FINALIZE_FLAG = "--stage finalize"
_NO_FINALIZE_STAGES = ["plan", "impl", "review"]
_WITH_FINALIZE_STAGES = ["plan", "impl", "review", "finalize"]
# (lane stages, whether the MUST_FIX ship-step requeue is listed): the second
# lane is the control that keeps each pin from passing vacuously.
_SHIP_LANES = [(_NO_FINALIZE_STAGES, False), (_WITH_FINALIZE_STAGES, True)]
_REQUEUE = "cw dev-queue requeue ACM-1 -c acme"


class TestFinalizeLessLaneRefusals:
    """#2765: each refusal site drops the ship step when finalize is not a stage."""

    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)

    @staticmethod
    def _seed_must_fix(
        tmp_path: Path, stages: list[str], sessions: list[Session]
    ) -> None:
        from cw.codex_review import CODEX_MUST_FIX_FINDINGS

        _write_acme_lane_pipeline(tmp_path, stages)
        task = make_blocked(stage=Stage.REVIEW, blocked_reason=CODEX_MUST_FIX_FINDINGS)
        seed_queue([task], sessions)

    @pytest.mark.parametrize(("stages", "ship_listed"), _SHIP_LANES)
    def test_approve_session_not_found(
        self, tmp_path: Path, stages: list[str], ship_listed: bool
    ) -> None:
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        self._seed_must_fix(tmp_path, stages, [])
        with pytest.raises(ApproveGateError, match="session not found") as exc:
            approve_ticket("ACM-1", "acme")
        assert (_FINALIZE_FLAG in str(exc.value)) is ship_listed
        assert _REQUEUE in str(exc.value)

    @pytest.mark.parametrize(("stages", "ship_listed"), _SHIP_LANES)
    def test_approve_not_at_approval_gate(
        self, tmp_path: Path, stages: list[str], ship_listed: bool
    ) -> None:
        from cw.dev_queue import approve_ticket
        from cw.exceptions import ApproveGateError

        task = make_blocked(stage=Stage.REVIEW)
        session = bound_session_for(task, last_result={"status": "stage_complete"})
        self._seed_must_fix(tmp_path, stages, [session])
        with pytest.raises(ApproveGateError, match="not at an approval gate") as exc:
            approve_ticket("ACM-1", "acme")
        assert (_FINALIZE_FLAG in str(exc.value)) is ship_listed
        assert _REQUEUE in str(exc.value)

    @pytest.mark.parametrize(("stages", "ship_listed"), _SHIP_LANES)
    def test_requeue_regress_refusal(
        self, tmp_path: Path, stages: list[str], ship_listed: bool
    ) -> None:
        from cw.dev_queue import precheck_requeue
        from cw.exceptions import RequeueStageError
        from cw.native_daemon import FakeNativeDaemonClient

        self._seed_must_fix(tmp_path, stages, [])
        with pytest.raises(RequeueStageError, match="would regress") as exc:
            precheck_requeue(
                "ACM-1", "acme", "plan", native_daemon=FakeNativeDaemonClient()
            )
        assert (_FINALIZE_FLAG in str(exc.value)) is ship_listed
        assert _REQUEUE in str(exc.value)

    @pytest.mark.parametrize(("stages", "ship_listed"), _SHIP_LANES)
    def test_unblock_not_park_marked(
        self, tmp_path: Path, stages: list[str], ship_listed: bool
    ) -> None:
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError

        task = make_blocked(stage=Stage.REVIEW)
        session = bound_session_for(task, last_result={"status": "stage_complete"})
        self._seed_must_fix(tmp_path, stages, [session])
        with pytest.raises(UnblockStateError, match="not park-marked") as exc:
            unblock_ticket("ACM-1", "acme")
        assert (_FINALIZE_FLAG in str(exc.value)) is ship_listed
        assert _REQUEUE in str(exc.value)

    @pytest.mark.parametrize(("stages", "finalize"), _SHIP_LANES)
    def test_unblock_concurrent_change_forwards_the_fact(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        stages: list[str],
        finalize: bool,
    ) -> None:
        """The concurrent-status branch re-reads a non-BLOCKED row, so no MUST_FIX
        rule can match there: the forwarding is pinned on the call itself."""
        import cw.dev_queue.requeue.unblock as requeue_mod
        from cw.dev_queue import unblock_ticket
        from cw.dev_queue.next_commands import refusal_suffix as real_suffix
        from cw.exceptions import UnblockStateError
        from cw.models import ReapReason

        task = make_blocked(stage=Stage.REVIEW)
        session = bound_session_for(task, reap_reason=ReapReason.SALVAGE_PARKED)
        self._seed_must_fix(tmp_path, stages, [session])
        real_load = load_dev_queue
        calls = 0

        def _flip_on_second_read() -> DevQueueStore:
            nonlocal calls
            calls += 1
            store = real_load()
            if calls > 1:
                store.tasks[0].status = QueueItemStatus.PENDING
            return store

        seen: list[object] = []

        def _spy(*args: Any, **kwargs: Any) -> str:
            seen.append(kwargs["finalize_in_pipeline"])
            return real_suffix(*args, **kwargs)

        monkeypatch.setattr(requeue_mod, "load_dev_queue", _flip_on_second_read)
        monkeypatch.setattr(requeue_mod, "refusal_suffix", _spy)
        with pytest.raises(UnblockStateError, match="concurrently"):
            unblock_ticket("ACM-1", "acme")
        assert seen == [finalize]


class TestUnblockRefusalsNameNextCommand:
    @pytest.fixture(autouse=True)
    def _acme(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        install_acme_client(tmp_path, monkeypatch)

    _SALVAGE_ONLY = (
        " unblock applies to salvage parks only (the bound session's reap_reason"
        " must be SALVAGE_PARKED)."
    )

    def test_not_blocked(self) -> None:
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError

        seed_queue([make_task(status=QueueItemStatus.PENDING)])
        with pytest.raises(UnblockStateError, match="expected BLOCKED_ON_USER") as exc:
            unblock_ticket("ACM-1", "acme")
        assert self._SALVAGE_ONLY in str(exc.value)
        assert "Run: `cw dev-queue wait ACM-1 -c acme`" in str(exc.value)

    def test_session_not_found(self) -> None:
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError

        seed_queue([make_blocked(stage=Stage.PLAN)])
        with pytest.raises(UnblockStateError, match="session not found") as exc:
            unblock_ticket("ACM-1", "acme")
        assert self._SALVAGE_ONLY in str(exc.value)
        assert "Run: `cw dev-queue requeue ACM-1 -c acme`" in str(exc.value)

    def test_not_salvage_parked_names_approve_for_a_gate(self) -> None:
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError

        case = CASES["rule9_review_gate"]
        seed_queue(
            [case.task],
            [bound_session_for(case.task, last_result=case.session_last_result)],
        )
        with pytest.raises(UnblockStateError, match="not park-marked") as exc:
            unblock_ticket("ACM-1", "acme")
        assert self._SALVAGE_ONLY in str(exc.value)
        assert f"Run: `{_ACME_APPROVE}`" in str(exc.value)

    def test_concurrent_change(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import cw.dev_queue.requeue.unblock as requeue_mod
        from cw.dev_queue import unblock_ticket
        from cw.exceptions import UnblockStateError
        from cw.models import ReapReason

        task = make_blocked(stage=Stage.IMPL)
        seed_queue(
            [task], [bound_session_for(task, reap_reason=ReapReason.SALVAGE_PARKED)]
        )
        real_load = load_dev_queue
        calls = 0

        def _flip_on_second_read() -> DevQueueStore:
            nonlocal calls
            calls += 1
            store = real_load()
            if calls > 1:
                store.tasks[0].status = QueueItemStatus.PENDING
            return store

        monkeypatch.setattr(requeue_mod, "load_dev_queue", _flip_on_second_read)
        with pytest.raises(UnblockStateError, match="concurrently") as exc:
            unblock_ticket("ACM-1", "acme")
        assert "Run: `cw dev-queue wait ACM-1 -c acme`" in str(exc.value)


# ---------------------------------------------------------------------------
# TestRowBranchSurvivesLifecycle — TicketTask.branch is never cleared (#2948)
# ---------------------------------------------------------------------------

_ADOPTED_BRANCH = "feature/adopted-x"


class TestRowBranchSurvivesLifecycle:
    """#2948 (v49): the row's recorded branch is identity, not episode state, so
    no status transition, cancel or requeue may drop it."""

    @pytest.mark.parametrize(
        "new_status",
        [
            QueueItemStatus.PENDING,
            QueueItemStatus.CANCELLED,
            QueueItemStatus.COMPLETED,
            QueueItemStatus.BLOCKED_ON_USER,
        ],
    )
    def test_transition_keeps_branch(self, new_status: QueueItemStatus) -> None:
        task = _make_ticket_task(
            ticket_id="T-9",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="sess-9",
            branch=_ADOPTED_BRANCH,
        )

        transition_task_status(task, new_status)

        assert task.status == new_status
        assert task.branch == _ADOPTED_BRANCH

    def test_cancel_keeps_branch(self) -> None:
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="T-9", client="client-a", branch=_ADOPTED_BRANCH
                    )
                ]
            )
        )

        cancel_ticket("T-9", "client-a")

        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.CANCELLED
        assert task.branch == _ADOPTED_BRANCH

    def test_requeue_keeps_branch(self, tmp_path: Path) -> None:
        from cw.dev_queue import requeue_ticket

        workspace = tmp_path / "ws"
        workspace.mkdir()
        write_clients_yaml(ClientSpec("client-a", workspace))
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="T-9",
                        client="client-a",
                        status=QueueItemStatus.BLOCKED_ON_USER,
                        stage=Stage.PLAN,
                        branch=_ADOPTED_BRANCH,
                    )
                ]
            )
        )

        requeue_ticket("T-9", "client-a")

        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.branch == _ADOPTED_BRANCH


class TestAddTicketIfAbsent:
    """Strict add (#3045 R8): any existing row blocks; unknown client propagates."""

    def test_inserts_into_empty_queue(self) -> None:
        _seed_clients_with_debt_lane()
        result = add_ticket_if_absent(_strict_task("S-1"))
        assert result is StrictAddResult.INSERTED
        assert [t.ticket_id for t in load_dev_queue().tasks] == ["S-1"]

    @pytest.mark.parametrize(
        "status",
        [
            QueueItemStatus.FAILED,
            QueueItemStatus.CANCELLED,
            QueueItemStatus.BLOCKED_ON_USER,
        ],
    )
    def test_any_existing_status_blocks_without_sibling(
        self, status: QueueItemStatus
    ) -> None:
        _seed_clients_with_debt_lane()
        store = load_dev_queue()
        store.tasks.append(_strict_task("S-2", status=status))
        save_dev_queue(store)
        assert add_ticket_if_absent(_strict_task("S-2")) is StrictAddResult.ROW_EXISTS
        assert len(load_dev_queue().tasks) == 1

    def test_unknown_client_propagates(self) -> None:
        with pytest.raises(UnknownClientError):
            add_ticket_if_absent(_strict_task("S-3", client="nobody"))

    def test_undeclared_lane_propagates(self) -> None:
        _seed_clients_with_debt_lane()
        with pytest.raises(LaneNotFoundError):
            add_ticket_if_absent(_strict_task("S-4", lane="ghost"))


class TestStrictAddAudit:
    """Insert audit (#3045 review fix): recorded under the lock, only on insert."""

    def test_insert_records_ticket_enqueued_and_runs_callback_under_lock(self) -> None:
        from cw import _lock_guard
        from cw.events import read_events
        from cw.exceptions import DEV_QUEUE_LOCK_NAME

        _seed_clients_with_debt_lane()
        calls: list[tuple[str, ...]] = []

        def on_inserted() -> None:
            calls.append(tuple(lock.name for lock in _lock_guard.held_locks()))

        result = add_ticket_if_absent(_strict_task("A-1"), on_inserted=on_inserted)
        assert result is StrictAddResult.INSERTED
        assert calls == [(DEV_QUEUE_LOCK_NAME,)]
        [event] = read_events(event_types=[OrchestratorEventType.TICKET_ENQUEUED])
        assert dict(event.payload) == {
            "ticket_id": "A-1",
            "client": "acme",
            "priority": 0,
            "stage": "plan",
        }

    def test_row_exists_records_nothing_and_skips_callback(self) -> None:
        from cw.events import read_events

        _seed_clients_with_debt_lane()
        add_ticket_if_absent(_strict_task("A-2"))
        calls: list[str] = []
        result = add_ticket_if_absent(
            _strict_task("A-2"), on_inserted=lambda: calls.append("ran")
        )
        assert result is StrictAddResult.ROW_EXISTS
        assert calls == []
        assert (
            len(read_events(event_types=[OrchestratorEventType.TICKET_ENQUEUED])) == 1
        )

    def test_emit_ticket_enqueued_payload_is_pinned(self) -> None:
        from cw.dev_queue.crud import emit_ticket_enqueued
        from cw.events import read_events

        emit_ticket_enqueued(
            build_queued_task("A-3", "acme", lane="debt", stage=Stage.PLAN, priority=7)
        )
        [event] = read_events(event_types=[OrchestratorEventType.TICKET_ENQUEUED])
        assert dict(event.payload) == {
            "ticket_id": "A-3",
            "client": "acme",
            "priority": 7,
            "stage": "plan",
        }


class TestBuildQueuedTask:
    def test_sets_never_spawned_and_defaults(self) -> None:
        task = build_queued_task("B-1", "acme", lane="debt")
        assert task.ever_spawned is False
        assert task.stage is Stage.PLAN
        assert task.priority == 0
        assert task.lane == "debt"
        assert task.scope_hint is None

    def test_passes_fields_through(self) -> None:
        task = build_queued_task(
            "B-2",
            "acme",
            lane="fast",
            stage=Stage.IMPL,
            priority=3,
            scope_hint="large",
            signoff="operator",
            hold_finalize="manual",
        )
        assert (task.stage, task.priority, task.scope_hint) == (Stage.IMPL, 3, "large")
        assert task.signoff == "operator"
        assert task.hold_finalize == "manual"

    def test_invalid_ticket_id_raises_validation_error(self) -> None:
        with pytest.raises(ValidationError):
            build_queued_task("bad id!", "acme", lane="default")


def _seed_clients_with_debt_lane() -> None:
    from tests._clients_yaml import ClientSpec, write_clients_yaml

    write_clients_yaml(
        ClientSpec(
            name="acme",
            workspace_path=".",
            lanes=[{"name": "default"}, {"name": "debt"}],
        )
    )


def _strict_task(
    ticket_id: str,
    *,
    client: str = "acme",
    lane: str = "debt",
    status: QueueItemStatus = QueueItemStatus.PENDING,
) -> TicketTask:
    return build_queued_task(ticket_id, client, lane=lane, stage=Stage.PLAN).model_copy(
        update={"status": status}
    )


class TestGateNotRunParksAtImplAndReview:
    """#4268: Step 2.5 and Step 3b park ``gate_not_run`` at their own stage.

    The generic Rule 5 park already handles any stage: BLOCKED_ON_USER, the
    stage kept, disposition ``gate_not_run``, and no unproductive charge.
    """

    @pytest.mark.parametrize(
        ("stage", "blocker_stage"),
        [(Stage.IMPL, "stage2_impl"), (Stage.REVIEW, "stage3_review")],
    )
    def test_gate_not_run_parks_and_keeps_the_stage(
        self, tmp_path: Path, stage: Stage, blocker_stage: str
    ) -> None:
        from cw.dispatch import apply_staged_decision

        task = _make_ticket_task(
            ticket_id="GNR-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        clients = {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }
        last_result: dict[str, object] = {
            "status": "blocked",
            "pr": None,
            "blocker": {
                "stage": blocker_stage,
                "reason": "gate_not_run",
                "retry_eligible": False,
                "details": "Step 2.5 gate not run: gate 3; job none",
            },
        }

        apply_staged_decision(task, "blocked", last_result, clients)

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == stage
        assert task.disposition == "gate_not_run"
        assert task.blocked_reason == "gate_not_run"
        assert task.unproductive_attempts == 0

    @pytest.mark.parametrize("stage", [Stage.IMPL, Stage.REVIEW])
    def test_gate_not_run_charges_no_unproductive_attempt(
        self, tmp_path: Path, stage: Stage
    ) -> None:
        from cw.dispatch.routing.stage_failure import _route_stage_failure

        task = _make_ticket_task(
            ticket_id="GNR-2",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        blocker: dict[str, object] = {"stage": "stage2_impl", "reason": "gate_not_run"}
        _route_stage_failure(
            task,
            {"test-client": ClientConfig(name="test-client", workspace_path=tmp_path)},
            "blocked",
            {"status": "blocked", "blocker": blocker},
            blocker,
            "gate_not_run",
            "gate_not_run",
            claim_unproductive=True,
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == stage
        assert task.unproductive_attempts == 0


class TestPostedCommentsMigration:
    """Schema v70 (#4598) backfills ``posted_comments``."""

    @staticmethod
    def _raw(**row: object) -> dict[str, object]:
        base = {"ticket_id": "T-1", "client": "test-client", "status": "pending"}
        return {"schema_version": 68, "tasks": [{**base, **row}]}

    def test_migrate_fills_posted_comments(self) -> None:
        migrated = migrate_dev_queue(self._raw())
        assert migrated["schema_version"] == DEV_QUEUE_SCHEMA_VERSION == 71
        assert migrated["tasks"][0]["posted_comments"] == []

    def test_migrate_preserves_posted_comments(self) -> None:
        claims = [{"comment_id": "IC_a", "session_id": "s", "stage": "plan"}]
        migrated = migrate_dev_queue(self._raw(posted_comments=claims))
        assert migrated["tasks"][0]["posted_comments"] == claims


class TestGateReleaseOnApproval:
    """#4605: a recipe's release is saved with the approval, or not at all."""

    @staticmethod
    def _approve(
        stage: Stage, *, plan_reviewed: bool | None = None, session_id: str = "s-1"
    ) -> GateRelease:
        from cw.dev_queue import _approve_ticket_locked, dev_queue_lock

        release = GateRelease(
            recipe="recipe-under-test",
            from_stage=stage,
            session_id=session_id,
            predicate_snapshot={"files": 3},
            released_at=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
        )
        with dev_queue_lock():
            _approve_ticket_locked(
                "GEN-500", "genhealth", plan_reviewed=plan_reviewed, release=release
            )
        return release

    def test_saved_on_an_advance(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        _seed_gate_row(tmp_config_dir, tmp_path)

        release = self._approve(Stage.REVIEW)

        assert _only_row().stage is Stage.FINALIZE
        assert _only_row().gate_releases == [release]

    def test_saved_on_a_signoff_park(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_gate_row(tmp_config_dir, tmp_path, signoff=True)

        release = self._approve(Stage.REVIEW)

        assert _only_row().status is QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert _only_row().gate_releases == [release]

    def test_saved_on_a_plan_requeue(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        plan_park: dict[str, object] = {"status": "plan_pending_approval"}
        _seed_gate_row(
            tmp_config_dir, tmp_path, stage=Stage.PLAN, last_result=plan_park
        )

        release = self._approve(Stage.PLAN, plan_reviewed=False)

        row = _only_row()
        assert (row.stage, row.status) == (Stage.PLAN, QueueItemStatus.PENDING)
        assert row.gate_releases == [release]

    def test_a_second_release_is_appended(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        task = _seed_gate_row(tmp_config_dir, tmp_path)
        first = self._approve(Stage.REVIEW)
        parked = task.model_copy(update={"gate_releases": _only_row().gate_releases})
        save_dev_queue(DevQueueStore(tasks=[parked]))

        second = self._approve(Stage.REVIEW, session_id="s-2")

        assert _only_row().gate_releases == [first, second]

    def test_not_saved_when_the_finalize_hold_declines(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        task = _seed_gate_row(tmp_config_dir, tmp_path)
        held = task.model_copy(update={"hold_finalize": "manual"})
        save_dev_queue(DevQueueStore(tasks=[held]))

        self._approve(Stage.REVIEW)

        assert _only_row().stage is Stage.REVIEW
        assert _only_row().gate_releases == []

    def test_not_saved_when_an_operator_stop_declines(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        TestStageStopRelease._seed(
            tmp_config_dir, tmp_path, held=False, status="plan_pending_approval"
        )

        self._approve(Stage.PLAN, plan_reviewed=True)

        assert _only_row().stage is Stage.PLAN
        assert _only_row().gate_releases == []

    def test_not_saved_when_the_approval_is_refused(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        _seed_gate_row(tmp_config_dir, tmp_path, last_result={"status": "shipped"})

        with pytest.raises(ApproveGateError):
            self._approve(Stage.REVIEW)

        assert _only_row().gate_releases == []

    def test_a_human_approval_records_no_release(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        from cw.dev_queue import approve_ticket

        _seed_gate_row(tmp_config_dir, tmp_path)

        approve_ticket("GEN-500", "genhealth")

        assert _only_row().stage is Stage.FINALIZE
        assert _only_row().gate_releases == []
