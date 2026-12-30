"""Tests for cw.codex_limit_window, the host-wide codex usage-limit hold (#4171)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

from cw import codex_limit_window as window
from cw.codex_limit_window import (
    CODEX_USAGE_LIMITED_UNTIL_KEY,
    arm_codex_usage_limit,
    clear_codex_usage_limit,
    load_codex_usage_limited_until,
    merge_and_save_codex_usage_limited_until,
    parse_codex_usage_limit_reset,
    record_codex_usage_limit_cleared,
)
from cw.config import orchestrator_config_file
from cw.dispatch_state import load_usage_limited_until
from cw.events import read_events
from cw.models import OrchestratorConfig, OrchestratorEventType
from tests._shared.dispatch_fixtures import (
    seed_codex_usage_limit_window,
    seed_usage_limit_window,
)
from tests._shared.sidecar_failures import fail_state_writes

_NY = ZoneInfo("America/New_York")
# A Saturday morning, 2026-12-12 09:00 local.
_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=_NY)
_MESSAGE = "You\u2019ve hit your usage limit. Try again at 3:05 PM."
_LATER = "You\u2019ve hit your usage limit. Try again later."
_DEFAULT_BACKOFF = OrchestratorConfig().usage_limit_backoff_seconds


def _sidecar() -> dict[str, object]:
    from cw import dispatch_state

    path = dispatch_state.DISPATCH_STATE_FILE
    if not path.exists():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _armed() -> list[dict[str, object]]:
    events = read_events(event_types=[OrchestratorEventType.USAGE_LIMIT_ARMED])
    return [dict(e.payload) for e in events]


@pytest.fixture
def local_now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Pin the module's host-zone clock to :data:`_NOW`."""
    monkeypatch.setattr(window, "_local_now", lambda: _NOW)
    return _NOW


class TestParseReset:
    def test_a_time_only_reset_is_today_in_the_host_zone(self) -> None:
        assert parse_codex_usage_limit_reset(_MESSAGE, now=_NOW) == datetime(
            2026, 12, 12, 15, 6, tzinfo=_NY
        )

    def test_am_and_twelve_o_clock(self) -> None:
        noon = parse_codex_usage_limit_reset("try again at 12:00 PM", now=_NOW)
        midnight = parse_codex_usage_limit_reset("try again at 12:30 AM", now=_NOW)
        assert noon == datetime(2026, 12, 12, 12, 1, tzinfo=_NY)
        assert midnight == datetime(2026, 12, 12, 0, 31, tzinfo=_NY)

    @pytest.mark.parametrize(
        ("day", "suffix"), [(1, "st"), (2, "nd"), (3, "rd"), (4, "th"), (22, "nd")]
    )
    def test_a_dated_reset_with_each_ordinal_suffix(
        self, day: int, suffix: str
    ) -> None:
        message = f"or try again at Jan {day}{suffix}, 2027 9:15 AM."
        assert parse_codex_usage_limit_reset(message, now=_NOW) == datetime(
            2027, 1, day, 9, 16, tzinfo=_NY
        )

    def test_a_dated_reset_across_dst_takes_its_own_offset(self) -> None:
        winter = datetime(2027, 3, 1, 9, 0, tzinfo=_NY)
        reset = parse_codex_usage_limit_reset(
            "try again at Mar 20th, 2027 3:05 PM", now=winter
        )
        assert reset is not None
        assert reset.utcoffset() == timedelta(hours=-4)
        assert winter.utcoffset() == timedelta(hours=-5)

    @pytest.mark.parametrize(
        "message",
        [
            _LATER,
            "You\u2019ve hit your usage limit.",
            "try again in 3 hours",
            "try again at 13:05 PM",
            "try again at 0:05 AM",
            "try again at Feb 30th, 2027 3:05 PM",
            "try again at Foo 3rd, 2027 3:05 PM",
            "try again at 3:75 PM",
        ],
    )
    def test_no_usable_reset_is_none(self, message: str) -> None:
        assert parse_codex_usage_limit_reset(message, now=_NOW) is None


class TestLoad:
    def test_no_sidecar_is_none(self) -> None:
        assert load_codex_usage_limited_until() is None

    @pytest.mark.parametrize(
        "value", ["2000-01-01T00:00:00+00:00", "2999-01-01T00:00:00", "garbage", 7]
    )
    def test_lapsed_naive_and_garbage_values_are_ignored(self, value: object) -> None:
        from cw.dispatch_state import mutate_dispatch_state

        def _write(payload: dict[str, object]) -> bool:
            payload[CODEX_USAGE_LIMITED_UNTIL_KEY] = value
            return True

        mutate_dispatch_state(_write)
        assert load_codex_usage_limited_until() is None

    def test_a_live_hold_loads(self) -> None:
        until = datetime.now(UTC) + timedelta(hours=1)
        seed_codex_usage_limit_window(until)
        assert load_codex_usage_limited_until() == until


class TestMergeAndSave:
    def test_the_later_window_wins(self) -> None:
        later = datetime.now(UTC) + timedelta(hours=2)
        earlier = later - timedelta(hours=1)
        assert merge_and_save_codex_usage_limited_until(later) is True
        assert merge_and_save_codex_usage_limited_until(earlier) is False
        assert load_codex_usage_limited_until() == later

    def test_a_failed_write_is_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        attempts = fail_state_writes(monkeypatch)
        until = datetime.now(UTC) + timedelta(hours=1)
        assert merge_and_save_codex_usage_limited_until(until) is False
        assert len(attempts) == 1


@pytest.mark.usefixtures("local_now")
class TestArm:
    @freeze_time("2026-12-12T14:00:00Z")
    def test_arming_persists_then_emits_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="cw.codex_limit_window"):
            until = arm_codex_usage_limit(_MESSAGE, ticket_id="T-1")
        assert until == datetime(2026, 12, 12, 15, 6, tzinfo=_NY)
        assert load_codex_usage_limited_until() == until
        assert _armed() == [
            {
                "backend": "codex",
                "ticket_id": "T-1",
                "until": until.isoformat(),
                "source": "parsed_reset",
            }
        ]
        assert (
            "codex usage limit reported for T-1: holding codex-backend dispatch "
            f"until {until.isoformat()}; lift early with: "
            "cw dev-queue usage-limit clear-codex"
        ) in caplog.messages

    @freeze_time("2026-12-12T14:00:00Z")
    def test_an_unparsed_reset_takes_the_flat_backoff(self) -> None:
        until = arm_codex_usage_limit(_LATER, ticket_id="T-1")
        assert until == datetime.now(UTC) + timedelta(seconds=_DEFAULT_BACKOFF)
        assert _armed()[0]["source"] == "flat_backoff"

    @freeze_time("2026-12-12T14:00:00Z")
    def test_a_rearm_inside_a_later_hold_emits_nothing(self) -> None:
        seed_codex_usage_limit_window(datetime.now(UTC) + timedelta(days=1))
        assert arm_codex_usage_limit(_MESSAGE, ticket_id="T-1") is None
        assert _armed() == []

    @freeze_time("2026-12-12T14:00:00Z")
    def test_a_failed_write_emits_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fail_state_writes(monkeypatch)
        assert arm_codex_usage_limit(_MESSAGE, ticket_id="T-1") is None
        assert _armed() == []

    @freeze_time("2026-12-12T14:00:00Z")
    def test_an_event_oserror_is_swallowed(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _boom(*_args: object, **_kwargs: object) -> str:
            msg = "event log full"
            raise OSError(msg)

        monkeypatch.setattr(window, "record_usage_limit_armed", _boom)
        with caplog.at_level(logging.WARNING, logger="cw.codex_limit_window"):
            until = arm_codex_usage_limit(_MESSAGE, ticket_id="T-1")
        assert until is not None
        assert load_codex_usage_limited_until() == until
        assert any("event log full" in m for m in caplog.messages)

    @freeze_time("2026-12-12T14:00:00Z")
    def test_a_broken_orchestrator_yaml_uses_the_default_backoff(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        path = orchestrator_config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("usage_limit_backoff_seconds: [not, an, int]\n", "utf-8")
        with caplog.at_level(logging.WARNING, logger="cw.codex_limit_window"):
            until = arm_codex_usage_limit(_LATER, ticket_id="T-1")
        assert until == datetime.now(UTC) + timedelta(seconds=_DEFAULT_BACKOFF)
        assert any("orchestrator.yaml could not be read" in m for m in caplog.messages)

    @freeze_time("2026-12-12T14:00:00Z")
    def test_the_configured_backoff_is_used(self) -> None:
        path = orchestrator_config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("usage_limit_backoff_seconds: 600\n", "utf-8")
        until = arm_codex_usage_limit(_LATER, ticket_id="T-1")
        assert until == datetime.now(UTC) + timedelta(seconds=600)

    @freeze_time("2026-12-12T14:00:00Z")
    def test_the_claude_window_is_untouched(self) -> None:
        arm_codex_usage_limit(_MESSAGE, ticket_id="T-1")
        assert load_usage_limited_until() == {}
        assert "usage_limited_until" not in _sidecar()


class TestClear:
    def test_clear_removes_a_live_hold(self) -> None:
        until = datetime.now(UTC) + timedelta(hours=1)
        seed_codex_usage_limit_window(until)
        assert clear_codex_usage_limit() == until
        assert CODEX_USAGE_LIMITED_UNTIL_KEY not in _sidecar()

    def test_clear_with_nothing_is_none(self) -> None:
        assert clear_codex_usage_limit() is None

    def test_clear_drops_a_lapsed_key_and_returns_none(self) -> None:
        from cw.dispatch_state import mutate_dispatch_state

        def _write(payload: dict[str, object]) -> bool:
            payload[CODEX_USAGE_LIMITED_UNTIL_KEY] = "2000-01-01T00:00:00+00:00"
            return True

        mutate_dispatch_state(_write)
        assert clear_codex_usage_limit() is None
        assert CODEX_USAGE_LIMITED_UNTIL_KEY not in _sidecar()

    def test_clear_leaves_the_claude_window(self) -> None:
        claude = datetime.now(UTC) + timedelta(hours=3)
        seed_usage_limit_window("acme", claude)
        seed_codex_usage_limit_window(datetime.now(UTC) + timedelta(hours=1))
        clear_codex_usage_limit()
        assert load_usage_limited_until() == {"acme": claude}

    def test_a_failed_clear_write_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seed_codex_usage_limit_window(datetime.now(UTC) + timedelta(hours=1))
        fail_state_writes(monkeypatch)
        with pytest.raises(OSError, match="disk full"):
            clear_codex_usage_limit()

    def test_the_cleared_event_payload(self) -> None:
        old = datetime(2026, 12, 12, 20, 6, tzinfo=UTC)
        record_codex_usage_limit_cleared(old)
        (event,) = read_events(event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED])
        payload = dict(event.payload)
        cleared_at = payload.pop("cleared_at")
        assert isinstance(cleared_at, str)
        assert payload == {
            "backend": "codex",
            "trigger": "operator",
            "clients_affected": [],
            "sessions_affected": 0,
            "detected_at": None,
            "cleared_by": "",
            "old_until": old.isoformat(),
            "rows_released": [],
            "forced": False,
            "probe": "skipped",
        }
