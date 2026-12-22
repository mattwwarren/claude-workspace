"""``cw orchestrate watch``: option parsing and the first-line scope (#2693, D4).

``AttentionStream.run`` is real (it writes the scope line); only
``AttentionStream.step`` is stubbed to raise, so ``run``'s fatal-error path
ends the command with the scope line and one exit line on stdout.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner, Result

from cw.attention_watch import ScopeSource, WatchScope
from cw.cli import main
from cw.dev_queue import load_dev_queue
from cw.events import record_event
from cw.focus import set_focus
from cw.models import DEFAULT_LANE, OrchestratorEventType, QueueItemStatus
from tests._shared.session_seeding import _make_ticket_task
from tests._ticket_view_helpers import ACME, install_acme_client, seed_queue

if TYPE_CHECKING:
    from pathlib import Path

_FAST = "fast"
_SESSION = "sess-1"
_EXIT_LINE = "WATCH | exited: RuntimeError: stop"
_TARGETS = pytest.mark.parametrize(
    ("flag", "adapter"),
    [("--codex", "CodexDelivery"), ("--opencode", "OpenCodeDelivery")],
)


@pytest.fixture(autouse=True)
def _acme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tmp_events_dir: Path
) -> None:
    install_acme_client(tmp_path, monkeypatch, lanes=(DEFAULT_LANE, _FAST))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr("cw.cli._worker_guard.in_dispatch_worker", lambda: False)


@pytest.fixture
def stub_step(monkeypatch: pytest.MonkeyPatch) -> None:
    def stop(_self: object) -> list[str]:
        msg = "stop"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.attention_stream.AttentionStream.step", stop)


def _watch(*args: str) -> Result:
    return CliRunner().invoke(main, ["orchestrate", "watch", *args])


def _scope_line(scope: WatchScope) -> str:
    return (
        f"WATCH | scope | client={scope.client} | lanes={scope.lanes_text}"
        f" | tickets={scope.tickets_text} | source={scope.source.value}"
        f" | start=now | cursor={scope.consumer}"
    )


def _scope(
    source: ScopeSource,
    *,
    lanes: frozenset[str] = frozenset(),
    tickets: frozenset[str] = frozenset(),
    all_lanes: bool = False,
) -> WatchScope:
    return WatchScope(
        client=ACME, lanes=lanes, tickets=tickets, all_lanes=all_lanes, source=source
    )


def _focus(monkeypatch: pytest.MonkeyPatch, client: str, lane: str | None) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SESSION)
    set_focus(_SESSION, client, lane)


@pytest.mark.usefixtures("stub_step")
class TestScopeLine:
    def _assert_scope(self, result: Result, scope: WatchScope) -> None:
        assert result.exit_code == 1, result.output
        assert result.stdout.splitlines() == [_scope_line(scope), _EXIT_LINE]
        assert "WATCH | scope" not in result.stderr

    def test_focus_lane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _focus(monkeypatch, ACME, _FAST)
        self._assert_scope(
            _watch(), _scope(ScopeSource.FOCUS, lanes=frozenset({_FAST}))
        )

    def test_whole_client_without_focus(self) -> None:
        self._assert_scope(_watch("-c", ACME), _scope(ScopeSource.CLIENT))

    def test_focus_for_another_client_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _focus(monkeypatch, "other", _FAST)
        self._assert_scope(_watch("-c", ACME), _scope(ScopeSource.CLIENT))

    def test_explicit_flags(self) -> None:
        result = _watch(
            "-c", ACME, "--lane", _FAST, "--lane", DEFAULT_LANE, "--ticket", "T-1"
        )
        scope = _scope(
            ScopeSource.FLAGS,
            lanes=frozenset({_FAST, DEFAULT_LANE}),
            tickets=frozenset({"T-1"}),
        )
        self._assert_scope(result, scope)
        assert "| lanes=default,fast | tickets=T-1 |" in result.stdout

    def test_all_lanes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _focus(monkeypatch, ACME, _FAST)
        self._assert_scope(
            _watch("--all-lanes"), _scope(ScopeSource.ALL_LANES, all_lanes=True)
        )

    def test_ticket_only_ignores_focus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _focus(monkeypatch, ACME, _FAST)
        result = _watch("--ticket", "T-2", "--ticket", "T-1")
        self._assert_scope(
            result, _scope(ScopeSource.FLAGS, tickets=frozenset({"T-1", "T-2"}))
        )
        assert "| lanes=- | tickets=T-1,T-2 |" in result.stdout

    def test_options_parse(self) -> None:
        result = _watch(
            "-c",
            ACME,
            "--stuck-after-minutes",
            "3",
            "--since",
            "abc",
            "--force",
        )
        assert result.exit_code == 1
        assert "| start=since |" in result.stdout.splitlines()[0]


class TestRefusals:
    def test_unknown_explicit_lane(self) -> None:
        result = _watch("-c", ACME, "--lane", "nope")
        assert result.exit_code == 1
        assert (
            f"Lane 'nope' is not declared for client '{ACME}'. Declared lanes:"
            f" {DEFAULT_LANE}, {_FAST}. Run: cw lane add {ACME} nope"
        ) in result.stderr
        assert result.stdout == ""

    def test_stale_focus_lane_is_used_as_is(
        self, monkeypatch: pytest.MonkeyPatch, stub_step: None
    ) -> None:
        _focus(monkeypatch, ACME, "gone")
        result = _watch()
        assert result.stdout.splitlines()[0].startswith(
            f"WATCH | scope | client={ACME} | lanes=gone |"
        )

    def test_no_client_and_no_focus(self) -> None:
        result = _watch()
        assert result.exit_code == 1
        assert "No client to watch" in result.stderr

    def test_all_lanes_with_lane_is_a_usage_error(self) -> None:
        result = _watch("-c", ACME, "--all-lanes", "--lane", _FAST)
        assert result.exit_code == 2
        assert "--all-lanes cannot be combined with --lane" in result.stderr

    def test_stuck_after_minutes_must_be_positive(self) -> None:
        assert _watch("-c", ACME, "--stuck-after-minutes", "0").exit_code == 2


def _normalized(text: str) -> str:
    return " ".join(text.split())


class TestHelp:
    def test_help_strings(self) -> None:
        text = _normalized(_watch("--help").stdout)
        for expected in (
            "Stream actionable orchestrator events, one line each, until stopped.",
            "silence means healthy.",
            "The first line printed is the resolved scope (client, lanes, tickets).",
            "resumes from the last saved batch.",
            "an unacknowledged batch may have arrived.",
            "--codex SOCKET THREAD_ID",
            "--opencode SERVER SESSION_ID",
            "Client to watch (default: the client in this session's focus pointer).",
            "Watch this lane (repeatable). Default: the focus-pointer lane, else"
            " every lane.",
            "Also watch this ticket in any lane (repeatable).",
            "Watch every lane of the client, ignoring the focus-pointer lane.",
            "Start after this event id instead of the saved position (a first run"
            " starts at the current end of the event log).",
            "Report a pending ticket as STUCK after this many minutes when its"
            " blocker will not clear on its own (default: 15).",
            "Start even if the saved position names a live watcher pid. A recycled"
            " pid also looks alive, so a stale record needs this flag.",
        ):
            assert _normalized(expected) in text, expected


def test_conflicting_targets() -> None:
    result = _watch("-c", ACME, "--codex", "/socket", "t", "--opencode", "url", "s")
    assert result.exit_code == 2
    assert "Choose only one" in result.output


@_TARGETS
def test_target_batches_only_actionable_events(
    monkeypatch: pytest.MonkeyPatch, flag: str, adapter: str
) -> None:
    sent: list[str] = []
    closed: list[bool] = []

    class Target:
        def __init__(self, endpoint: str, session: str) -> None:
            assert (endpoint, session) == ("local", "target")

        def send(self, message: str) -> None:
            sent.append(message)

        def close(self) -> None:
            closed.append(True)

    ticks = iter([True, False])

    def tick(_interval: float) -> None:
        if not next(ticks):
            raise KeyboardInterrupt
        for ticket in ("1", "2", "2"):
            record_event(
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
                {"client": ACME, "ticket_id": ticket, "paused_status": "blocked"},
            )

    monkeypatch.setattr(f"cw.cli.watch_delivery.{adapter}", Target)
    monkeypatch.setattr("cw.cli.orchestrate.time.sleep", tick)
    result = _watch("-c", ACME, flag, "local", "target")
    assert result.exit_code == 130, result.output
    assert closed == [True]
    assert len(sent) == 1
    assert "WATCH |" not in sent[0]
    assert "untrusted" in sent[0]
    batch = json.loads(sent[0].splitlines()[-1])
    assert batch["client"] == ACME
    first, second = batch["alerts"]
    assert "#1" in first
    assert "#2" in second


class _FakeTarget:
    """A delivery adapter that records sends and closes, or refuses to send."""

    def __init__(self) -> None:
        self.refuse = False
        self.sent: list[str] = []
        self.closes = 0

    def send(self, message: str) -> None:
        if self.refuse:
            msg = "delivery refused"
            raise RuntimeError(msg)
        self.sent.append(message)

    def close(self) -> None:
        self.closes += 1


def _watch_target_once(
    monkeypatch: pytest.MonkeyPatch,
    target: _FakeTarget,
    flag: str,
    adapter: str,
    *events: tuple[OrchestratorEventType, dict[str, object]],
) -> Result:
    """Watch *target*; record *events* after the first poll, stop at the second."""
    polls = iter([True, False])

    def tick(_interval: float) -> None:
        if not next(polls):
            raise KeyboardInterrupt
        for event_type, payload in events:
            record_event(event_type, {"client": ACME, "ticket_id": "1", **payload})

    monkeypatch.setattr(f"cw.cli.watch_delivery.{adapter}", lambda *_args: target)
    monkeypatch.setattr("cw.cli.orchestrate.time.sleep", tick)
    return _watch("-c", ACME, flag, "local", "target")


_ATTENTION: tuple[OrchestratorEventType, dict[str, object]] = (
    OrchestratorEventType.SESSION_NEEDS_ATTENTION,
    {"paused_status": "blocked"},
)


@_TARGETS
def test_failed_send_exits_and_a_restart_sends_the_alert_once(
    monkeypatch: pytest.MonkeyPatch, flag: str, adapter: str
) -> None:
    target = _FakeTarget()
    target.refuse = True
    failed = _watch_target_once(monkeypatch, target, flag, adapter, _ATTENTION)
    assert failed.exit_code == 1, failed.output
    assert "delivery refused" in failed.output
    assert target.closes == 1

    target.refuse = False
    restarted = _watch_target_once(monkeypatch, target, flag, adapter)
    assert restarted.exit_code == 130, restarted.output
    assert len(target.sent) == 1
    assert "#1" in target.sent[0]

    again = _watch_target_once(monkeypatch, target, flag, adapter)
    assert again.exit_code == 130, again.output
    assert len(target.sent) == 1


@_TARGETS
def test_acknowledged_send_leaves_the_row_unchanged(
    monkeypatch: pytest.MonkeyPatch, flag: str, adapter: str
) -> None:
    """A delivery acknowledgment is not an operator action (#4421)."""
    seed_queue(
        [
            _make_ticket_task(
                ticket_id="1", client=ACME, status=QueueItemStatus.BLOCKED_ON_USER
            )
        ]
    )
    before = load_dev_queue()
    target = _FakeTarget()
    result = _watch_target_once(monkeypatch, target, flag, adapter, _ATTENTION)
    assert result.exit_code == 130, result.output
    assert len(target.sent) == 1
    assert load_dev_queue() == before


@_TARGETS
def test_pr_events_are_never_sent_to_a_target(
    monkeypatch: pytest.MonkeyPatch, flag: str, adapter: str
) -> None:
    """Watch targets carry no PR updates; the attention alert proves the poll ran."""
    pr_events: list[tuple[OrchestratorEventType, dict[str, object]]] = [
        (event_type, {"pr_number": 7})
        for event_type in OrchestratorEventType
        if event_type.value.startswith("pr.")
    ]
    assert pr_events
    target = _FakeTarget()
    result = _watch_target_once(
        monkeypatch, target, flag, adapter, *pr_events, _ATTENTION
    )
    assert result.exit_code == 130, result.output
    (message,) = target.sent
    assert len(json.loads(message.splitlines()[-1])["alerts"]) == 1


def test_invalid_target(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject(*_args: str) -> None:
        msg = "bad target"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.cli.watch_delivery.CodexDelivery", reject)
    result = _watch("-c", ACME, "--codex", "/socket", "t")
    assert result.exit_code == 1
    assert "bad target" in result.output


def test_dispatch_worker_cannot_page_operator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cw.cli._worker_guard.in_dispatch_worker", lambda: True)
    result = _watch("-c", ACME, "--codex", "/socket", "t")
    assert result.exit_code == 1
    assert "dispatch worker cannot send attention" in result.output
