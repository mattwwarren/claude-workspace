"""Acceptance: an idle dispatch loop stops growing the event inbox (#4026).

Real ``dispatch_tick`` runs against one client with an empty queue. The first
idle tick is logged; identical idle repeats are suppressed from the inbox but
kept in the ``dispatch_client_ticks.json`` snapshot, so every tick-freshness
reader still sees the newest tick time.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from freezegun import freeze_time

from cw.cli import main
from cw.config import save_state
from cw.dev_queue import add_ticket, save_dev_queue
from cw.dispatch import dispatch_tick
from cw.dispatch.gating.availability import _emit_availability_skip
from cw.dispatch.gating.disk_pressure import _DiskPressure, _emit_disk_pressure_skip
from cw.dispatch.gating.freshness import _emit_stale_skip
from cw.dispatch.gating.ssh_key import _emit_ssh_key_skip
from cw.dispatch.gating.usage_limit import _emit_usage_limit_skip_events
from cw.events import inbox_path, read_events
from cw.models import (
    CwState,
    DevQueueStore,
    DispatchSkipReason,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    TicketTask,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.orchestrate import latest_tick_summary_by_client
from cw.tick_snapshot import read_client_ticks, record_client_tick
from cw.watchdog import _check_dispatch_loop_liveness
from tests._clients_yaml import ClientSpec, write_clients_yaml

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import ClientConfig

_CLIENT = "acme"
_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_STEP = timedelta(seconds=30)
_IDLE_REPEATS = 5


@pytest.fixture
def acme_config(
    tmp_config_dir: Path, make_git_repo: Callable[..., Path]
) -> OrchestratorConfig:
    workspace = make_git_repo("workspace/acme")
    write_clients_yaml(ClientSpec(_CLIENT, workspace, default_branch="main"))
    return OrchestratorConfig(per_client_max_parallel={_CLIENT: 1})


def _tick(at: datetime, config: OrchestratorConfig) -> None:
    with freeze_time(at):
        dispatch_tick(config, native_daemon=FakeNativeDaemonClient())


def _ticks() -> list[OrchestratorEvent]:
    return read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])


def _inbox_shape() -> tuple[int, int]:
    data = inbox_path().read_bytes()
    return len(data), data.count(b"\n")


def _drain_queue() -> None:
    save_dev_queue(DevQueueStore(tasks=[]))
    save_state(CwState(sessions=[]))


class TestIdleLoopStopsGrowingTheInbox:
    def test_idle_repeats_append_nothing_and_readers_stay_fresh(
        self, acme_config: OrchestratorConfig
    ) -> None:
        _tick(_T0, acme_config)
        size, lines = _inbox_shape()
        assert len(_ticks()) == 1
        assert _ticks()[0].payload["skip_reason"] == DispatchSkipReason.NO_PENDING

        last = _T0
        for i in range(1, _IDLE_REPEATS + 1):
            last = _T0 + i * _STEP
            _tick(last, acme_config)

        assert _inbox_shape() == (size, lines)
        assert len(_ticks()) == 1
        assert latest_tick_summary_by_client()[_CLIENT].tick_at == last

        with freeze_time(last + timedelta(seconds=5)):
            result = CliRunner().invoke(main, ["dev-queue", "status"])
        assert result.exit_code == 0, result.output
        assert "STALE" not in result.output

        # 11.5 minutes after the only logged tick (past the 600 s threshold),
        # 9 minutes after the newest snapshot: dedupe alone would alarm here.
        alarm = _check_dispatch_loop_liveness(last + timedelta(minutes=9), acme_config)
        assert alarm is None

    def test_watchdog_still_alarms_when_snapshot_is_old_too(
        self, acme_config: OrchestratorConfig
    ) -> None:
        _tick(_T0, acme_config)
        _tick(_T0 + _STEP, acme_config)

        alarm = _check_dispatch_loop_liveness(
            _T0 + _STEP + timedelta(minutes=15), acme_config
        )

        assert alarm is not None

    def test_state_changes_reach_the_log(self, acme_config: OrchestratorConfig) -> None:
        _tick(_T0, acme_config)
        _tick(_T0 + _STEP, acme_config)
        assert len(_ticks()) == 1

        add_ticket(TicketTask(ticket_id="T-1", client=_CLIENT))
        _tick(_T0 + 2 * _STEP, acme_config)
        assert len(_ticks()) == 2
        assert _ticks()[-1].payload["claimed"] == 1

        _drain_queue()
        _tick(_T0 + 3 * _STEP, acme_config)
        assert len(_ticks()) == 3
        assert _ticks()[-1].payload["skip_reason"] == DispatchSkipReason.NO_PENDING

        _tick(_T0 + 4 * _STEP, acme_config)
        assert len(_ticks()) == 3

    def test_gate_tick_between_idle_ticks_makes_the_next_idle_log(
        self, acme_config: OrchestratorConfig
    ) -> None:
        # A gate site's tick (non-idle, so always logged) recorded through the
        # same helper every client-wide emitter uses.
        _tick(_T0, acme_config)
        with freeze_time(_T0 + _STEP):
            record_client_tick(
                {
                    "client": _CLIENT,
                    "claimed": 0,
                    "pending": 0,
                    "running": 0,
                    "cap": 1,
                    "skip_reason": DispatchSkipReason.FRESHNESS_GATE,
                }
            )
        assert len(_ticks()) == 2

        _tick(_T0 + 2 * _STEP, acme_config)

        assert len(_ticks()) == 3
        assert _ticks()[-1].payload["skip_reason"] == DispatchSkipReason.NO_PENDING


def _emit_gate_tick(gate: str, client: ClientConfig) -> None:
    common = {
        "session_statuses": {},
        "pending_count": 0,
        "running_count": 0,
        "cap": 1,
    }
    queue = DevQueueStore(tasks=[])
    if gate == "availability":
        _emit_availability_skip(client, queue, **common)
    elif gate == "disk_pressure":
        pressure = _DiskPressure(
            gated_gb=True,
            gated_inodes=False,
            free_gb=1.0,
            free_inodes=None,
            min_free_inodes=None,
        )
        _emit_disk_pressure_skip(
            client,
            queue,
            **common,
            emit=None,
            warned_disk_pressure=None,
            pressure=pressure,
            min_free_gb=5.0,
        )
    elif gate == "ssh_key":
        _emit_ssh_key_skip(
            client, queue, **common, emit=None, warned_ssh_key=None, remote_scheme="ssh"
        )
    elif gate == "freshness":
        _emit_stale_skip(
            client,
            queue,
            **common,
            emit=None,
            warned_stale=None,
            freshness_detail="main_behind",
        )
    else:
        _emit_usage_limit_skip_events(
            {client.name: client}, OrchestratorConfig(), CwState(sessions=[])
        )


class TestGateTicksGoThroughTheSnapshot:
    """Every client-wide gate tick updates the snapshot (#4026).

    Otherwise the "previous tick" a later idle tick is compared with would
    skip the gate tick and an idle tick after a gate would be wrongly dropped.
    """

    @pytest.mark.parametrize(
        ("gate", "reason"),
        [
            ("availability", DispatchSkipReason.AVAILABILITY_GATE),
            ("disk_pressure", DispatchSkipReason.DISK_PRESSURE_GATE),
            ("ssh_key", DispatchSkipReason.SSH_KEY_GATE),
            ("freshness", DispatchSkipReason.FRESHNESS_GATE),
            ("usage_limit", DispatchSkipReason.USAGE_LIMITED),
        ],
    )
    def test_gate_tick_is_logged_and_snapshotted(
        self,
        sample_client_config: ClientConfig,
        gate: str,
        reason: DispatchSkipReason,
    ) -> None:
        _emit_gate_tick(gate, sample_client_config)

        snapshot = read_client_ticks().clients[sample_client_config.name]
        assert snapshot.payload["skip_reason"] == reason
        assert _ticks()[-1].payload["skip_reason"] == reason
