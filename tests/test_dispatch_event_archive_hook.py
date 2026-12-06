"""Tests for the dispatch-loop event-archive retention step (#4026)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw._lock_guard import held_locks
from cw.dispatch import DispatchTickResult, run_dispatch_loop
from cw.event_archive_retention import read_sweep_status
from tests._clients_yaml import write_clients_yaml

if TYPE_CHECKING:
    from datetime import datetime

    from cw.models import ClientConfig


def _quiet_loop(monkeypatch: pytest.MonkeyPatch, client: ClientConfig) -> None:
    write_clients_yaml(client)
    monkeypatch.setattr("cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None)


class TestRunDispatchLoopEventArchiveHook:
    def test_loop_sweeps_archives_after_dispatch_tick(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _quiet_loop(monkeypatch, sample_client_config)
        order: list[str] = []
        monkeypatch.setattr(
            "cw.dispatch.loop.dispatch_tick",
            lambda *_a, **_k: (order.append("tick"), DispatchTickResult(spawned=0))[1],
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.auto_sweep_event_archives",
            lambda _config: order.append("archives"),
        )

        run_dispatch_loop(once=True, emit=None)

        assert order == ["tick", "archives"]

    def test_sweep_runs_with_no_guarded_lock_held(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _quiet_loop(monkeypatch, sample_client_config)
        held_at_call: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            "cw.dispatch.loop.auto_sweep_event_archives",
            lambda _config: held_at_call.append(tuple(held_locks())),
        )

        run_dispatch_loop(once=True, emit=None)

        assert held_at_call == [()]

    def test_sweep_error_does_not_stop_the_loop(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _quiet_loop(monkeypatch, sample_client_config)

        def _boom(_days: int, _now: datetime) -> None:
            msg = "events dir unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.event_archive_retention.sweep_event_archives", _boom)

        run_dispatch_loop(once=True, emit=None)

        status = read_sweep_status()
        assert status is not None
        assert status.status == "failed"
