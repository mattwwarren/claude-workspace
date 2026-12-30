"""Dispatch, repair and inbox fixtures: state/events/workspace dirs, client
configs, repair workspaces and the isolated backend config layers. A
registered plugin. Moved from ``tests/conftest.py`` (#2668).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw.models import (
    ClientConfig,
    DevQueueStore,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    TicketTask,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from datetime import datetime

    from cw.dispatch.tick import DispatchTickResult
    from tests._changelog_repair_helpers import FakeArmScript, FakeGhHead, LogEntry


@pytest.fixture
def no_loop_identity_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``run_dispatch_loop`` from forking git for its lock record (#4540).

    ``process_code_identity`` is memoized per process, so whether a loop runs a
    real ``git rev-parse`` depends on which tests the process ran before.
    ``subprocess`` polls the child with the process-wide ``time.sleep``: a test
    that patches ``time.sleep``, runs the loop and asserts on the recorded
    calls needs this fixture, or it fails when the memo is cold.
    """
    monkeypatch.setattr("cw.dispatch.loop.loop_record_fields", dict)


@pytest.fixture
def repair_workspace(tmp_path: Path) -> Path:
    """The client workspace both conflict-repair recipes' tests run against."""
    path = tmp_path / "client"
    path.mkdir()
    return path


@pytest.fixture
def log() -> list[LogEntry]:
    """The shared call/event log the conflict-repair fakes append to."""
    return []


@pytest.fixture
def head(monkeypatch: pytest.MonkeyPatch, log: list[LogEntry]) -> FakeGhHead:
    """The gh head read and disarm fake, installed for a conflict-repair test."""
    from tests._changelog_repair_helpers import FakeGhHead

    return FakeGhHead(log).install(monkeypatch)


@pytest.fixture
def arm(repair_workspace: Path) -> FakeArmScript:
    """The arm-script fake beside the conflict-repair client workspace."""
    from tests._changelog_repair_helpers import FakeArmScript

    return FakeArmScript(repair_workspace)


@pytest.fixture
def inline_repair_worker(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Run each launched repair job synchronously, in-process (#4269).

    Replaces ``spawn_repair_worker`` (over the autouse refusing stand-in): the
    job runs to its result while the launcher still holds the slot lock, so
    the next harvest sees it FINISHED. Returns the slots run, in order.
    """
    from cw.reconcile.review_recipes import repair_job
    from cw.reconcile.review_recipes.repair_job_worker import run_repair_job

    ran: list[Path] = []

    def _inline(slot: Path, _lock_fd: int) -> int:
        ran.append(slot)
        run_repair_job(slot)
        return os.getpid()

    monkeypatch.setattr(repair_job, "spawn_repair_worker", _inline)
    return ran


@pytest.fixture
def repair_events(monkeypatch: pytest.MonkeyPatch, log: list[LogEntry]) -> None:
    """Record the recipe's events into ``log``.

    Not autouse: conftest autouse would apply to the whole suite. The two
    conflict-repair test modules opt in with
    ``pytestmark = pytest.mark.usefixtures("repair_events")``.
    """
    from tests._changelog_repair_helpers import track_events

    track_events(monkeypatch, log)


@pytest.fixture
def tmp_state_dir(tmp_config_dir: Path) -> Path:
    """Return the state directory within tmp_config_dir."""
    return tmp_config_dir / ".local" / "share" / "cw"


@pytest.fixture
def tmp_events_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect cw.config.EVENTS_DIR to tmp_path."""
    events_dir = tmp_path / ".local" / "share" / "cw" / "events"
    events_dir.mkdir(parents=True)
    monkeypatch.setattr("cw.config.EVENTS_DIR", events_dir)
    return events_dir


def _spy_inbox_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the offset of every ``_read_lines_after_offset`` call."""
    import cw.events as events_mod

    reads: list[int] = []
    real_reader = events_mod._read_lines_after_offset

    def counting_reader(offset: int, anchor: bytes = b"") -> object:
        reads.append(offset)
        return real_reader(offset, anchor)

    monkeypatch.setattr(events_mod, "_read_lines_after_offset", counting_reader)
    return reads


def _spy_parse_lines(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the line count of every ``_parse_lines`` call."""
    import cw.events as events_mod

    parsed: list[int] = []
    real_parse = events_mod._parse_lines

    def counting_parse(lines: list[str]) -> object:
        parsed.append(len(lines))
        return real_parse(lines)

    monkeypatch.setattr(events_mod, "_parse_lines", counting_parse)
    return parsed


def _seed_inbox_with_cursor(old: int, newer: int) -> tuple[str, list[str]]:
    """Record *old* events, a cursor event, then *newer* events.

    Returns ``(cursor_id, newer_ids)``. The caller must have the events dir
    redirected (``tmp_events_dir``, or the autouse ``tmp_config_dir``).
    """
    from cw.events import record_event

    event_type = OrchestratorEventType.PR_REGISTERED
    for i in range(old):
        record_event(event_type, {"n": i})
    cursor = record_event(event_type, {"n": "cursor"})
    newer_ids = [record_event(event_type, {"n": old + i}).id for i in range(newer)]
    return cursor.id, newer_ids


#: Substring of the ``cw.events`` warning for a named cursor that fell out of
#: the inbox (#4039 lost-cursor regression tests share it).
CURSOR_MISS = "not found in inbox"


def assert_cursor_miss_count(caplog: pytest.LogCaptureFixture, expected: int) -> None:
    """Assert *caplog* holds exactly *expected* lost-cursor warnings."""
    misses = [r for r in caplog.records if CURSOR_MISS in r.getMessage()]
    assert len(misses) == expected, [r.getMessage() for r in misses]


# ---------------------------------------------------------------------------
# Dispatch fixtures (hoisted from tests/test_dispatch.py, #2503)
# ---------------------------------------------------------------------------


# Env vars that point codex or opencode at a config layer outside the
# per-test HOME (#3055). Cleared by ``isolated_backend_layers``.
_BACKEND_CONFIG_ENV_VARS = (
    "CODEX_HOME",
    "OPENCODE_CONFIG",
    "OPENCODE_CONFIG_DIR",
    "OPENCODE_CONFIG_CONTENT",
)


@pytest.fixture
def isolated_backend_layers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Hide every backend MCP config layer the per-test HOME does not own.

    Clears the codex/opencode config env vars and empties
    ``cw.backend_mcp_config._SYSTEM_LAYERS`` so a developer's real
    ``/etc/opencode`` or ``/etc/codex`` never reaches a test. HOME is already
    isolated by the autouse ``_isolate_home`` fixture (#3055). The per-test
    HOME sits below ``tmp_path``, so the walk's home-stop never fires; a
    ``.git`` marker at ``tmp_path`` ends the project-layer walk there instead
    (#3817).
    """
    import cw.backend_mcp_config
    from tests._backend_mcp_helpers import stop_project_walk_at

    for name in _BACKEND_CONFIG_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cw.backend_mcp_config, "_SYSTEM_LAYERS", {})
    stop_project_walk_at(tmp_path)


@pytest.fixture
def project_walk_stops_at_state_dir() -> None:
    """Stop the project-layer walk at the test state dir (O2b hermeticity).

    A courier turn's scratch cwd sits under ``state_dir()``, which is not under
    the test HOME, so the walk would otherwise climb to the developer's real
    home and read its ``~/.codex/config.toml``. A ``.git`` marker at
    ``state_dir()`` ends the walk there, the same guard the backend
    project-chain tests use. Not autouse: a module opts in with
    ``pytest.mark.usefixtures`` beside ``isolated_backend_layers``.
    """
    from cw.config import state_dir
    from tests._backend_mcp_helpers import stop_project_walk_at

    stop_project_walk_at(state_dir())


@pytest.fixture
def tmp_dispatch_dirs(tmp_config_dir: Path) -> Path:
    """Return tmp_path; state isolation is handled by the autouse fixture."""
    return tmp_config_dir


@pytest.fixture
def workspace_dir(make_git_repo: Callable[[str], Path]) -> Path:
    """Return a real git repo to host the fake client.

    dispatch_tick now calls ``create_worktree`` on this dir, so it must
    be a real git repo with at least one commit.
    """
    return make_git_repo("workspace/test-project")


@pytest.fixture
def sample_client_config(workspace_dir: Path, tmp_path: Path) -> ClientConfig:
    """A ClientConfig for use with dispatch tests.

    Sets worktree_base to a tmp_path subdirectory so create_worktree
    writes test worktrees under tmp_path (not ~/.cw/wt/), preventing
    stale-directory accumulation across test runs.
    """
    return ClientConfig(
        name="test-client",
        workspace_path=workspace_dir,
        default_branch="main",
        worktree_base=tmp_path / "worktrees",
        blocked_result_requeue_enabled=True,
    )


@pytest.fixture
def simple_config() -> OrchestratorConfig:
    """OrchestratorConfig with cap=1 for test-client."""
    return OrchestratorConfig(
        tick_interval_seconds=30,
        per_client_max_parallel={"test-client": 1},
    )


@pytest.fixture
def breaker_config() -> OrchestratorConfig:
    """OrchestratorConfig with a low lane circuit-breaker threshold for tests.

    ``simple_config`` plus ``lane_circuit_breaker_threshold=2``. Shared by
    ``tests/test_dispatch.py`` and ``tests/test_dispatch_lane_circuit.py``
    (#2696); a test needing other auto-resume knobs uses
    ``breaker_config.model_copy(update={...})``.
    """
    return OrchestratorConfig(
        tick_interval_seconds=30,
        per_client_max_parallel={"test-client": 1},
        lane_circuit_breaker_threshold=2,
        lane_circuit_auto_resume_minutes=15,
    )


@pytest.fixture
def review_monitor_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """Isolate every path ``.claude/scripts/review_monitor.py`` writes (#2499).

    Points the script's central state dir, legacy state file, ship-it pending
    inbox and Desktop action queue under *tmp_path* (all are bound at import,
    so the autouse ``tmp_config_dir`` / ``_isolate_home`` never reach them),
    empties the canonical repo-path overrides, and clears the
    ``functools.lru_cache`` on ``_get_our_username`` at setup and teardown so
    no test sees another's faked GitHub login. Returns the central state dir.
    Logic: ``tests/_review_monitor_helpers.isolate_state``.
    """
    from tests import _review_monitor_helpers as helpers

    central = helpers.isolate_state(monkeypatch, tmp_path)
    yield central
    helpers.get("_get_our_username").cache_clear()


# ---------------------------------------------------------------------------
# Usage-limit window and clear helpers (#3547)
# ---------------------------------------------------------------------------


def advancing_tick(
    real_tick: Callable[..., DispatchTickResult],
    captured: list[dict[str, datetime]],
    *,
    after: Mapping[int, Callable[[], None]],
    stop_on_call: int = 3,
) -> Callable[..., DispatchTickResult]:
    """A ``dispatch_tick`` stand-in for multi-tick ``run_dispatch_loop`` tests.

    Each call records the ``usage_limited_until`` it was handed into
    *captured*, raises ``KeyboardInterrupt`` on call *stop_on_call*, and
    otherwise runs *real_tick* and then ``after[n]()`` (1-based) when present,
    so a hook lands inside the tick, before the loop's post-tick arm. The
    three older local copies in ``tests/test_dispatch.py`` stay as they are.
    """
    calls = 0

    def _tick(*args: object, **kwargs: object) -> DispatchTickResult:
        nonlocal calls
        calls += 1
        windows = kwargs.get("usage_limited_until")
        if not isinstance(windows, dict):
            msg = f"dispatch_tick was called without a window mapping: {windows!r}"
            raise TypeError(msg)
        captured.append(dict(windows))
        if calls == stop_on_call:
            raise KeyboardInterrupt
        result = real_tick(*args, **kwargs)
        hook = after.get(calls)
        if hook is not None:
            hook()
        return result

    return _tick


def seed_usage_limit_window(client: str, until: datetime) -> None:
    """Persist one client's usage-limit window through the production writer."""
    from cw.dispatch_state import merge_and_save_usage_limited_until

    merge_and_save_usage_limited_until({client: until})


def seed_codex_usage_limit_window(until: datetime) -> None:
    """Persist the host-wide codex hold through its production writer (#4171)."""
    from cw.codex_limit_window import merge_and_save_codex_usage_limited_until

    merge_and_save_codex_usage_limited_until(until)


def seed_stamped_row(
    client: str, ticket_id: str, *, next_eligible_at: datetime, **overrides: object
) -> None:
    """Enqueue one PENDING row carrying a ``next_eligible_at`` stamp."""
    from cw.dev_queue import add_ticket
    from tests._shared.session_seeding import _make_ticket_task

    task = _make_ticket_task(
        ticket_id=ticket_id,
        client=client,
        next_eligible_at=next_eligible_at,
        **overrides,
    )
    if not add_ticket(task):
        msg = f"seed_stamped_row: {client}/{ticket_id} was not inserted"
        raise AssertionError(msg)


def write_client_with_operator(
    workspace_path: Path,
    *,
    name: str = "test-client",
    login: str = "operator-login",
    worker_model: str | None = None,
) -> None:
    """Write one client whose ``operator_github_login`` is set, so no gh runs."""
    from tests._clients_yaml import ClientSpec, write_clients_yaml

    write_clients_yaml(
        ClientSpec(
            name,
            workspace_path,
            worker_model=worker_model,
            extra={"operator_github_login": login},
        ),
        ensure_workspaces=True,
    )


SWEEP_CLIENT = "acme"
SWEEP_TICKET = "1823"


def sweep_event(
    ticket_id: str = SWEEP_TICKET, *, session_id: str | None = None
) -> OrchestratorEvent:
    """A SESSION_COMPLETED event for the pre-lock REVIEW sweeps.

    *session_id* is added to the payload only when given, so the default stays
    the legacy ``{"ticket_id": ...}`` event the ``branch_behind_main`` sweep
    tests use; the tip sweep needs it to match a row by session.
    """
    payload: dict[str, object] = {"ticket_id": ticket_id}
    if session_id is not None:
        payload["session_id"] = session_id
    return OrchestratorEvent(
        type=OrchestratorEventType.SESSION_COMPLETED, payload=payload
    )


def stub_head(monkeypatch: pytest.MonkeyPatch, sha: str | None) -> None:
    """Stub the HEAD probe where the REVIEW gate reads it (``review_gates``)."""
    from cw.dispatch import review_gates

    monkeypatch.setattr(review_gates, "current_head_sha", lambda _path: sha)


def sweep_row(
    worktree: Path | None,
    *,
    ticket_id: str = SWEEP_TICKET,
    status: QueueItemStatus = QueueItemStatus.RUNNING,
    stage: Stage = Stage.REVIEW,
    **overrides: object,
) -> TicketTask:
    """One REVIEW row for the sweep client, carrying *worktree*."""
    from tests._shared.session_seeding import _make_ticket_task

    return _make_ticket_task(
        ticket_id=ticket_id,
        client=SWEEP_CLIENT,
        status=status,
        stage=stage,
        worktree_path=worktree,
        **overrides,
    )


def sweep_clients(
    tmp_path: Path, *, worktree_base: Path | None = None
) -> dict[str, ClientConfig]:
    """The sweep client on ``main``, rooted at *tmp_path*."""
    return {
        SWEEP_CLIENT: ClientConfig(
            name=SWEEP_CLIENT,
            workspace_path=tmp_path,
            default_branch="main",
            worktree_base=worktree_base,
        )
    }


def sweep_resolve(
    tmp_path: Path,
    *rows: TicketTask,
    events: list[OrchestratorEvent] | None = None,
    worktree_base: Path | None = None,
) -> frozenset[tuple[str, str]]:
    """Run ``resolve_conflicting_branches`` over *rows* for the sweep client."""
    from cw.dispatch.branch_freshness import resolve_conflicting_branches

    return resolve_conflicting_branches(
        events if events is not None else [sweep_event()],
        DevQueueStore(tasks=list(rows)),
        sweep_clients(tmp_path, worktree_base=worktree_base),
    )
