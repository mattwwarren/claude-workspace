"""Shared setup for the ``cw dev-queue show`` / ticket-view / refusal tests
(#2691, #2692).

Holds only what ``test_dev_queue_next_commands.py``, ``test_ticket_view.py``,
``test_cli_dev_queue_show.py``, ``test_dev_queue_refusal.py``,
``test_cli_dev_queue_refusals.py``, ``test_cli_dev_queue_settle.py``,
``test_dev_queue.py`` and ``test_cli.py`` share and ``tests/conftest.py``
lacks, plus the row and event readers :func:`queue_row` and :func:`events_of`
that ``test_dev_queue_operator_constraints.py`` and
``test_cli_review_constrain.py`` share (#2964; the older private ``_row`` /
``_events`` copies in the resolve tests are deliberately not migrated). No
``test_`` prefix, so pytest does not collect it (same convention as
``tests/_reconcile_helpers.py``). ``make_resolutions`` builds the sized
operator-resolution ledgers the resolve and metadata tests share (#2727).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from click.testing import CliRunner, Result

from cw.cli import main
from cw.codex_review import CODEX_MUST_FIX_FINDINGS
from cw.config import concurrency_override_file
from cw.dev_queue import (
    AWAITING_OPERATOR_DISPOSITION,
    BRANCH_STALENESS_GATE_DISPOSITION,
    FINALIZE_GATE_HELD_DISPOSITION,
    REVIEW_HEALTH_GATE_DISPOSITION,
    REVIEW_STALENESS_GATE_DISPOSITION,
    load_dev_queue,
    save_dev_queue,
)
from cw.events import read_events
from cw.models import (
    DEFAULT_LANE,
    ConcurrencyOverrides,
    DevQueueStore,
    LaneConcurrencyOverride,
    MustFixOverride,
    QueueItemStatus,
    ReapReason,
    Stage,
    StagePipelineConfig,
)
from cw.models.operator_constraint import OperatorConstraint
from cw.models.operator_resolution import OperatorResolution
from cw.native_daemon import FakeNativeDaemonClient
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_ticket_task,
    _seed_sessions,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    import pytest

    from cw.models import (
        ClientConfig,
        OrchestratorEvent,
        OrchestratorEventType,
        Session,
        TicketTask,
    )

ACME = "acme"
ACME_TICKET = "ACM-1"
PLAN_PENDING: dict[str, object] = {"status": "plan_pending_approval"}
REVIEW_PENDING: dict[str, object] = {"status": "review_pending_approval"}
_PREFIX = f"cw dev-queue {{verb}} {ACME_TICKET} -c {ACME}"


def seed_queue(tasks: Sequence[TicketTask], sessions: Sequence[Session] = ()) -> None:
    """Persist *tasks* as the whole dev queue and append *sessions* to state."""
    save_dev_queue(DevQueueStore(tasks=list(tasks)))
    if sessions:
        _seed_sessions(*sessions)


def bound_session_for(task: TicketTask, **session_overrides: object) -> Session:
    """A daemon ``Session`` whose ``id`` is *task*'s ``session_id``."""
    kwargs: dict[str, object] = {
        "id": task.session_id,
        "client": task.client,
        "name": f"{task.client}/auto-dev/{task.ticket_id}",
    }
    kwargs.update(session_overrides)
    return _make_daemon_session(**kwargs)


def write_lane_client(
    client: str,
    workspace: Path,
    *,
    lanes: Sequence[str] = (DEFAULT_LANE,),
    attempt_ceiling: int | bool | None = None,
    paused: bool = False,
    signoff: str | None = None,
    finalize_gate: str | None = None,
    lane_stages: Mapping[str, Sequence[str]] | None = None,
    client_stages: Sequence[str] | None = None,
) -> None:
    """Write a one-client ``clients.yaml`` whose lanes carry the given settings.

    ``attempt_ceiling``, ``paused``, ``signoff`` and ``finalize_gate`` apply to
    every lane in *lanes*; ``attempt_ceiling=False`` is the lane's explicit
    "no ceiling". *lane_stages* maps a lane name to its ``pipeline.stages``
    override; *client_stages* sets the client-level ``pipeline.stages`` (#2760).
    """
    lane_entries: list[dict[str, object]] = []
    for name in lanes:
        entry: dict[str, object] = {"name": name}
        if attempt_ceiling is not None:
            entry["attempt_ceiling"] = attempt_ceiling
        if paused:
            entry["paused"] = True
        if signoff is not None:
            entry["signoff"] = signoff
        if finalize_gate is not None:
            entry["finalize_gate"] = finalize_gate
        if lane_stages is not None and name in lane_stages:
            entry["pipeline"] = {"stages": list(lane_stages[name])}
        lane_entries.append(entry)
    spec = (
        ClientSpec(client, workspace, lanes=lane_entries)
        if client_stages is None
        else ClientSpec(
            client,
            workspace,
            lanes=lane_entries,
            extra={"pipeline": {"stages": list(client_stages)}},
        )
    )
    write_clients_yaml(spec, ensure_workspaces=True)


def patch_roster(
    monkeypatch: pytest.MonkeyPatch, live_ids: set[str] | None
) -> FakeNativeDaemonClient:
    """Point the ``show`` and CLI ``requeue`` roster reads at a fake.

    The fake holds *live_ids*; ``None`` makes the roster unreadable (the
    fail-closed read returns None). Patches ``cw.ticket_view`` (the row view)
    ``cw.cli.dev_queue.crud`` (``dev_queue_requeue``'s daemon client) and
    ``cw.cli.dev_queue.recover`` (``recover-red-pr``'s).
    """
    fake = FakeNativeDaemonClient()
    if live_ids is None:
        fake.roster_unreadable = True
    else:
        fake._live.update(live_ids)
    monkeypatch.setattr("cw.ticket_view.get_native_daemon_client", lambda: fake)
    monkeypatch.setattr("cw.cli.dev_queue.crud.get_native_daemon_client", lambda: fake)
    monkeypatch.setattr(
        "cw.cli.dev_queue.recover.get_native_daemon_client", lambda: fake
    )
    return fake


def install_acme_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lanes: Sequence[str] = (DEFAULT_LANE, "fast"),
) -> FakeNativeDaemonClient:
    """The ``acme`` client with *lanes* and an empty, readable roster."""
    write_lane_client(ACME, tmp_path / "ws", lanes=lanes)
    return patch_roster(monkeypatch, set())


def write_lane_override(
    client: str,
    lane: str,
    *,
    paused: bool | None = None,
    consecutive_spawn_errors: int = 0,
    override: LaneConcurrencyOverride | None = None,
) -> None:
    """Write ``concurrency_overrides.json`` with one lane override.

    *override*, when given, is written verbatim and *paused* /
    *consecutive_spawn_errors* are ignored, so a test can seed the #2696
    pause metadata.
    """
    lane_override = (
        override
        if override is not None
        else LaneConcurrencyOverride(
            paused=paused, consecutive_spawn_errors=consecutive_spawn_errors
        )
    )
    overrides = ConcurrencyOverrides(lanes={f"{client}/{lane}": lane_override})
    path = concurrency_override_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(overrides.model_dump_json())


def write_stuck_lane() -> None:
    """Pause ``acme``'s default lane by circuit breaker with no auto-resume.

    A PENDING row in that lane is stuck (``lane_circuit_paused``) with the
    remedy ``cw lane resume acme default``. Moved from the identical private
    ``_stuck_lane`` copies in ``test_attention_stream.py`` and
    ``test_cli_dev_queue_wait_handoff.py`` (#3976).
    """
    write_lane_override(
        ACME,
        DEFAULT_LANE,
        override=LaneConcurrencyOverride(
            paused=True,
            pause_source="circuit_breaker",
            pause_trigger="spawn_errors",
            consecutive_spawn_errors=3,
            circuit_auto_resume_at=None,
        ),
    )


def make_task(**overrides: object) -> TicketTask:
    """An ``acme`` ``ACM-1`` row with *overrides* applied."""
    kwargs: dict[str, object] = {"ticket_id": ACME_TICKET, "client": ACME}
    kwargs.update(overrides)
    return _make_ticket_task(**kwargs)


def make_blocked(**overrides: object) -> TicketTask:
    """A BLOCKED_ON_USER ``ACM-1`` row bound to session ``sess-1``."""
    kwargs: dict[str, object] = {
        "status": QueueItemStatus.BLOCKED_ON_USER,
        "session_id": "sess-1",
    }
    kwargs.update(overrides)
    return make_task(**kwargs)


def make_override() -> MustFixOverride:
    """A recorded MUST_FIX override with fixed field values."""
    return MustFixOverride(
        actor="alice",
        reason="false positive",
        reviewed_sha="a" * 40,
        finding_ids=[],
        recorded_at=datetime(2026, 10, 15, tzinfo=UTC),
    )


_RESOLUTION_AT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def make_resolutions(sizes: Sequence[int]) -> list[OperatorResolution]:
    """One ``OperatorResolution`` per size: *size* UTF-8 bytes of distinct text.

    Entry ``i`` has ``round=i + 1``, ``actor="octo-operator"``,
    ``recorded_at=_RESOLUTION_AT`` and text ``chr(ord("a") + i) * size``
    (ASCII, so one char is one byte). Entries are distinct, so none is a
    duplicate of the latest (#2727).
    """
    return [
        OperatorResolution(
            text=chr(ord("a") + i) * size,
            recorded_at=_RESOLUTION_AT,
            actor="octo-operator",
            round=i + 1,
        )
        for i, size in enumerate(sizes)
    ]


def make_constraints(count: int) -> list[OperatorConstraint]:
    """*count* ``OperatorConstraint`` entries, the constraint twin of the above.

    Entry ``i`` has ``round=i + 1``, ``actor="octo-operator"``,
    ``recorded_at=_RESOLUTION_AT``, the default ``kind`` and text
    ``constraint {i + 1}`` (#4051).
    """
    return [
        OperatorConstraint(
            text=f"constraint {i + 1}",
            recorded_at=_RESOLUTION_AT,
            actor="octo-operator",
            round=i + 1,
        )
        for i in range(count)
    ]


# The finalize Step 4.0 park sentinel (#2767): rule 0c and the #2779
# review-less release key on its stamp.
STEP40_PARK: dict[str, object] = {
    "status": "review_pending_approval",
    "stage_reached": "stage4a_merge_gate",
    "scope": {"tier": "large"},
}
# The worktree HEAD the #2779 review-less release binds to under test.
ROW_HEAD = "f00dfacef00dfacef00dfacef00dfacef00dface"


def patch_row_head(monkeypatch: pytest.MonkeyPatch, sha: str | None = ROW_HEAD) -> None:
    """Make the review-less release read *sha* as the row's worktree HEAD."""
    monkeypatch.setattr(
        "cw.dev_queue.review_less_release._row_head", lambda *_a, **_kw: sha
    )


def without_review_stage(client: ClientConfig) -> ClientConfig:
    """*client* with a ``[plan, impl, finalize]`` pipeline (no review stage)."""
    stages = [Stage.PLAN, Stage.IMPL, Stage.FINALIZE]
    return client.model_copy(update={"pipeline": StagePipelineConfig(stages=stages)})


def cmd(verb: str, extra: str = "") -> str:
    """``cw dev-queue <verb> ACM-1 -c acme [extra]``."""
    base = _PREFIX.format(verb=verb)
    return f"{base} {extra}" if extra else base


def invoke_dev_queue(*args: str) -> Result:
    """Run ``cw dev-queue <args>`` through Click's ``CliRunner``."""
    return CliRunner().invoke(main, ["dev-queue", *args])


def stdout_lines(result: Result) -> list[str]:
    """*result*'s stdout, split into lines."""
    return result.stdout.splitlines()


def gh_pr_view_json(repo: str, number: int, state: str = "OPEN") -> str:
    """The ``gh pr view --json state,url`` reply the hold verb requests (#3634)."""
    return json.dumps(
        {"state": state, "url": f"https://github.com/{repo}/pull/{number}"}
    )


def queue_row(ticket_id: str = ACME_TICKET) -> TicketTask:
    """The persisted dev-queue row for *ticket_id* (the first match)."""
    return next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)


def events_of(*event_types: OrchestratorEventType) -> list[OrchestratorEvent]:
    """Every recorded event of *event_types*, oldest first."""
    return list(read_events(event_types=list(event_types)))


@dataclass(frozen=True)
class Case:
    """One row state, the session bound to it, and the expected commands."""

    task: TicketTask
    session_last_result: dict[str, object] | None = None
    with_session: bool = True
    reap_reason: ReapReason | None = None
    expected: list[str] = field(default_factory=list)

    def session(self) -> Session | None:
        if not self.with_session or self.task.session_id is None:
            return None
        return bound_session_for(
            self.task,
            last_result=self.session_last_result,
            reap_reason=self.reap_reason,
        )


def _must_fix(**overrides: object) -> TicketTask:
    """A REVIEW-stage codex MUST_FIX park with *overrides* applied."""
    return make_blocked(
        stage=Stage.REVIEW, blocked_reason=CODEX_MUST_FIX_FINDINGS, **overrides
    )


_OVERRIDE_CMD = cmd("approve", '--override-must-fix --reason "<why>"')
_SHIP_CMD = cmd("requeue", "--stage finalize")
#: Rule 6c's last step (#3042): a real defect goes back to impl.
_REGRESS_CMD = cmd("requeue", "--stage impl --regress")
_CONFIRM_MUST_FIX = "review_confirm_must_fix"
_REVIEW_HELD = "review_operator_actionable"


def _review_held(**overrides: object) -> TicketTask:
    """A REVIEW-stage ``review_operator_actionable`` park (#3862)."""
    return make_blocked(stage=Stage.REVIEW, blocked_reason=_REVIEW_HELD, **overrides)


def _confirm_must_fix(**overrides: object) -> TicketTask:
    """A REVIEW-stage ``review_confirm_must_fix`` park (#3042)."""
    return make_blocked(
        stage=Stage.REVIEW, blocked_reason=_CONFIRM_MUST_FIX, **overrides
    )


CASES: dict[str, Case] = {
    "rule0_signoff": Case(
        make_task(status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF, stage=Stage.REVIEW),
        with_session=False,
        expected=[cmd("approve")],
    ),
    "rule0_finalize_gate_held": Case(
        make_blocked(stage=Stage.REVIEW, disposition=FINALIZE_GATE_HELD_DISPOSITION),
        expected=[cmd("approve")],
    ),
    "rule0_finalize_held_no_session": Case(
        # Rule 0a (#2760): approve refuses at session-not-found, so the
        # operator's labelled requeue is listed instead.
        make_blocked(stage=Stage.REVIEW, disposition=FINALIZE_GATE_HELD_DISPOSITION),
        with_session=False,
        expected=[cmd("requeue", "--stage review")],
    ),
    "rule0_scope_hint_large_approval_gate": Case(
        make_blocked(
            stage=Stage.REVIEW, scope_hint="large", disposition="approval_gate"
        ),
        expected=[cmd("approve")],
    ),
    "rule0_scope_hint_large_plan_pending": Case(
        make_blocked(
            stage=Stage.PLAN, scope_hint="large", disposition="plan_pending_approval"
        ),
        session_last_result=PLAN_PENDING,
        expected=[cmd("approve")],
    ),
    "rule0_scope_hint_large_no_session": Case(
        make_blocked(
            stage=Stage.REVIEW, scope_hint="large", disposition="approval_gate"
        ),
        with_session=False,
        expected=[cmd("requeue", "--stage review")],
    ),
    "rule2_pending": Case(
        make_task(status=QueueItemStatus.PENDING),
        expected=[cmd("wait"), cmd("cancel")],
    ),
    "rule3_running": Case(
        make_task(status=QueueItemStatus.RUNNING, session_id="sess-1"),
        expected=[cmd("wait"), f"cw queue peek -c {ACME}"],
    ),
    "rule4_completed": Case(
        make_task(status=QueueItemStatus.COMPLETED),
        expected=[cmd("requeue", "--from-completed")],
    ),
    "rule4_failed": Case(
        make_task(status=QueueItemStatus.FAILED),
        expected=[cmd("requeue", "--from-failed")],
    ),
    "rule4_cancelled": Case(
        make_task(status=QueueItemStatus.CANCELLED),
        expected=[cmd("requeue", "--from-cancelled")],
    ),
    "rule5_scope_drift_no_session": Case(
        make_blocked(stage=Stage.IMPL, blocked_reason="plan_scope_drift"),
        with_session=False,
        expected=[cmd("approve", "--scope-drift <paths>"), cmd("requeue")],
    ),
    "rule6a_must_fix_override_recorded": Case(
        make_blocked(
            stage=Stage.REVIEW,
            blocked_reason=CODEX_MUST_FIX_FINDINGS,
            must_fix_override=make_override(),
        ),
        with_session=False,
        expected=[_SHIP_CMD, _OVERRIDE_CMD],
    ),
    "rule6_must_fix_no_session": Case(
        make_blocked(stage=Stage.REVIEW, blocked_reason=CODEX_MUST_FIX_FINDINGS),
        with_session=False,
        expected=[_OVERRIDE_CMD, _SHIP_CMD],
    ),
    "rule6d_review_operator_actionable": Case(
        _review_held(),
        with_session=False,
        expected=[cmd("requeue"), _REGRESS_CMD],
    ),
    "rule6a_scope_hint_large_ship_dropped": Case(
        _must_fix(must_fix_override=make_override(), scope_hint="large"),
        with_session=False,
        expected=[_OVERRIDE_CMD],
    ),
    "rule6_scope_hint_large_ship_dropped": Case(
        _must_fix(scope_hint="large"),
        with_session=False,
        expected=[_OVERRIDE_CMD],
    ),
    "rule6_hold_finalize_ship_dropped": Case(
        _must_fix(hold_finalize="manual"),
        with_session=False,
        expected=[_OVERRIDE_CMD],
    ),
    "rule6a_signoff_operator_ship_dropped": Case(
        _must_fix(must_fix_override=make_override(), signoff="operator"),
        with_session=False,
        expected=[_OVERRIDE_CMD],
    ),
    "rule6_scope_hint_small_keeps_ship": Case(
        _must_fix(scope_hint="small"),
        with_session=False,
        expected=[_OVERRIDE_CMD, _SHIP_CMD],
    ),
    "rule6c_confirm_must_fix": Case(
        _confirm_must_fix(),
        with_session=False,
        expected=[_OVERRIDE_CMD, _SHIP_CMD, _REGRESS_CMD],
    ),
    "rule6c_confirm_must_fix_overridden": Case(
        _confirm_must_fix(must_fix_override=make_override()),
        with_session=False,
        expected=[_SHIP_CMD, _OVERRIDE_CMD, _REGRESS_CMD],
    ),
    "rule6c_confirm_must_fix_scope_hint_large_ship_dropped": Case(
        _confirm_must_fix(scope_hint="large"),
        with_session=False,
        expected=[_OVERRIDE_CMD, _REGRESS_CMD],
    ),
    "rule6c_confirm_must_fix_hold_finalize_ship_dropped": Case(
        _confirm_must_fix(hold_finalize="manual"),
        with_session=False,
        expected=[_OVERRIDE_CMD, _REGRESS_CMD],
    ),
    "rule6c_confirm_must_fix_overridden_held_ship_dropped": Case(
        _confirm_must_fix(must_fix_override=make_override(), scope_hint="large"),
        with_session=False,
        expected=[_OVERRIDE_CMD, _REGRESS_CMD],
    ),
    "rule6b_attempt_cap_blocked": Case(
        make_blocked(
            stage=Stage.IMPL,
            disposition="attempt_cap_blocked",
            unproductive_attempts=10,
        ),
        with_session=False,
        expected=[cmd("requeue", "--reset-attempts")],
    ),
    "rule7_salvage_parked": Case(
        make_blocked(stage=Stage.IMPL),
        reap_reason=ReapReason.SALVAGE_PARKED,
        expected=[cmd("unblock"), cmd("requeue")],
    ),
    "rule8_awaiting_operator": Case(
        make_blocked(stage=Stage.IMPL, disposition=AWAITING_OPERATOR_DISPOSITION),
        with_session=False,
        expected=[cmd("requeue"), f"cw dev-queue drain --held -c {ACME}"],
    ),
    "rule8_scope_hint_large_review_health_park": Case(
        make_blocked(
            stage=Stage.REVIEW,
            scope_hint="large",
            disposition=REVIEW_HEALTH_GATE_DISPOSITION,
        ),
        with_session=False,
        expected=[cmd("requeue"), f"cw dev-queue drain --held -c {ACME}"],
    ),
    "rule8_review_artifacts_stale": Case(
        make_blocked(stage=Stage.REVIEW, disposition=REVIEW_STALENESS_GATE_DISPOSITION),
        session_last_result=REVIEW_PENDING,
        expected=[cmd("requeue"), f"cw dev-queue drain --held -c {ACME}"],
    ),
    "rule9_plan_gate": Case(
        make_blocked(stage=Stage.PLAN),
        session_last_result=PLAN_PENDING,
        expected=[cmd("approve"), cmd("requeue", "--stage plan")],
    ),
    "rule9_review_gate": Case(
        make_blocked(stage=Stage.REVIEW),
        session_last_result=REVIEW_PENDING,
        expected=[cmd("approve"), cmd("requeue", "--stage review")],
    ),
    "rule9_approval_gate_disposition": Case(
        make_blocked(stage=Stage.PLAN, disposition="approval_gate"),
        expected=[cmd("approve"), cmd("requeue", "--stage plan")],
    ),
    "rule9_scope_hint_small_approval_gate": Case(
        # Large-by-size (no scope_hint: large) is not a human-kept gate.
        make_blocked(
            stage=Stage.REVIEW, scope_hint="small", disposition="approval_gate"
        ),
        expected=[cmd("approve"), cmd("requeue", "--stage review")],
    ),
    "rule9_harden_gate_has_no_stage_flag": Case(
        # HARDEN is not a `requeue --stage` choice; requeue's own default
        # (the current stage) is the same move.
        make_blocked(stage=Stage.HARDEN, disposition="approval_gate"),
        expected=[cmd("approve"), cmd("requeue")],
    ),
    "rule10_plain_blocked_no_session": Case(
        make_blocked(stage=Stage.PLAN),
        with_session=False,
        expected=[cmd("requeue")],
    ),
    "rule11_branch_behind_main": Case(
        make_blocked(stage=Stage.REVIEW, disposition=BRANCH_STALENESS_GATE_DISPOSITION),
        session_last_result=REVIEW_PENDING,
        expected=[cmd("requeue")],
    ),
    "rule11_unknown_disposition": Case(
        make_blocked(stage=Stage.IMPL, disposition="some_future_park"),
        expected=[cmd("requeue")],
    ),
    "order_rule6_before_rule9": Case(
        make_blocked(stage=Stage.REVIEW, blocked_reason=CODEX_MUST_FIX_FINDINGS),
        session_last_result=REVIEW_PENDING,
        expected=[_OVERRIDE_CMD, _SHIP_CMD],
    ),
    "order_rule6b_before_rule9": Case(
        make_blocked(stage=Stage.PLAN, disposition="attempt_cap_blocked"),
        session_last_result=PLAN_PENDING,
        expected=[cmd("requeue", "--reset-attempts")],
    ),
    "order_rule7_before_rule9": Case(
        make_blocked(stage=Stage.PLAN, disposition="approval_gate"),
        reap_reason=ReapReason.SALVAGE_PARKED,
        expected=[cmd("unblock"), cmd("requeue")],
    ),
}
