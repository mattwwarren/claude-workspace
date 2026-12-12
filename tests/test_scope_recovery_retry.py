"""A retried plan scope drift park from claim to worker result (#4042).

Drives the dispatch seams on a real adopted park: the recovery, the claim, the
pre-spawn gate, the spawned worker's context and the routing of its result. The
repository, worktree, signed plan and installed scope gate are real; ``gh`` and
the daemon are scripted.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final, Unpack

import pytest
from click.testing import CliRunner
from freezegun import freeze_time

from cw.cli import main
from cw.codex_review import make_codex_blocked
from cw.config import get_client, load_state, save_state
from cw.dev_queue import (
    approve_ticket,
    cancel_ticket,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
)
from cw.dev_queue.next_commands import next_commands
from cw.dev_queue.plan_station_evidence import (
    PLAN_REVIEWER,
    PLAN_SOUNDNESS_REVIEWER,
)
from cw.dev_queue.scope_recovery_state import invalidate_scope_retry
from cw.dev_queue.scope_retry_check import check_open_retry
from cw.dev_queue.stage_entry import enter_stage
from cw.dispatch import apply_staged_decision, dispatch_tick
from cw.dispatch.claim import _spawn_claimed_task, preflight_before_spawn
from cw.dispatch.claim.scope_recovery_gate import hold_unready_scope_recovery
from cw.dispatch.scope_retry import (
    defer_unverified_retry,
    invalidate_open_scope_retry,
    route_retry_boundary_block,
)
from cw.executor import CodexCapabilityDiagnosis
from cw.merge_probe import GitFailedError
from cw.models import (
    DEFAULT_LANE,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
    occupies_lane_slot,
)
from cw.models.scope_recovery import open_retry
from cw.queue_rows import _revert_claimed_task_to_pending
from cw.session_retention import prune_sessions
from cw.stage_verification.impl_gates import measure_installed_scope
from cw.ticket_view import ViewSources, build_ticket_view
from tests._clients_yaml import ClientSpec, executor_backend_extra, write_clients_yaml
from tests._shared.git_repos import git_in
from tests._shared.merge_prerequisite_builders import claim_next
from tests._shared.review_builders import _plan_text
from tests._shared.scope_grant_builders import drift_details, make_grant
from tests._shared.scope_park_builders import (
    PARK_CLAUDE_SESSION,
    RECOVERY_BRANCH,
    RECOVERY_FENCE,
    RECOVERY_PR_URL,
    RECOVERY_SESSION,
    RECOVERY_SLUG,
    PlanStationHarness,
    build_recovery_park,
    recover_park,
    write_confirm_ledger,
)
from tests._ticket_view_helpers import ACME, ACME_TICKET, events_of, make_task

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.dev_queue.scope_recovery import RecoveryRequest
    from cw.dispatch.claim.outcome import _SpawnOutcome
    from cw.models import TicketTask
    from cw.models.scope_recovery import ScopeRecoveryAction, ScopeRecoveryReceipt
    from cw.models.ticket_view import ScopeDecisionView
    from cw.native_daemon import FakeNativeDaemonClient
    from tests._shared.scope_park_builders import RecoveryPark, RecoveryParkOptions

_REPLAN: Final[ScopeRecoveryAction] = "replan"
_RETRY: Final[ScopeRecoveryAction] = "retry-original-plan"
_GATE = "cw.dispatch.claim.scope_recovery_gate"
_OTHER = "9" * 40
_BASE_API = "repos/{owner}/{repo}/git/refs/heads/main"
_RETRY_SESSION = "sess-retry"
_OTHER_TICKET = "ACM-2"
_T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


@pytest.fixture
def make_park(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., RecoveryPark]:
    def _make(**kwargs: Unpack[RecoveryParkOptions]) -> RecoveryPark:
        park = build_recovery_park(tmp_path, make_git_repo, monkeypatch, **kwargs)
        monkeypatch.setattr(
            f"{_GATE}._resolve_repo_slug", lambda _git_dir: RECOVERY_SLUG
        )
        return park

    return _make


@pytest.fixture
def retried(
    make_park: Callable[..., RecoveryPark],
    mock_native_daemon: FakeNativeDaemonClient,
) -> RecoveryPark:
    """A park whose retry was applied: PENDING at IMPL under open authority."""
    park = make_park()
    park.bind()
    park.merge_blocker()
    assert recover_park(park, mock_native_daemon, _RETRY).outcome == "applied"
    return park


def _client_extra(park: RecoveryPark, extra: dict[str, object]) -> None:
    write_clients_yaml(
        ClientSpec(ACME, park.repo, worktree_base=park.worktree.parent, extra=extra)
    )


def _claim() -> TicketTask:
    claimed = claim_next(get_client(ACME), lane=DEFAULT_LANE)
    assert claimed is not None
    return claimed


def _gate() -> _SpawnOutcome | None:
    """Claim the row and run the pre-spawn recovery gate on it."""
    return hold_unready_scope_recovery(_claim(), get_client(ACME))


def _spawn(daemon: FakeNativeDaemonClient) -> _SpawnOutcome:
    return _spawn_claimed_task(
        _claim(),
        get_client(ACME),
        resolved_native_daemon=daemon,
        parent=None,
        emit=None,
    )


def _receipt(park: RecoveryPark) -> ScopeRecoveryReceipt:
    return park.row().scope_recoveries[-1]


def _streak(park: RecoveryPark) -> tuple[object, object, object]:
    receipt = _receipt(park)
    return (
        receipt.unverified_since,
        receipt.unverified_boundary,
        receipt.unverified_reported_at,
    )


def _pages() -> list[tuple[object, object]]:
    return [
        (event.payload["paused_status"], event.payload["breadcrumbs"])
        for event in events_of(OrchestratorEventType.SESSION_NEEDS_ATTENTION)
    ]


def _sentinel(
    park: RecoveryPark, details: str, *, reason: str = "impl_failed"
) -> dict[str, object]:
    return make_codex_blocked(
        ticket_id=ACME_TICKET,
        worktree=park.worktree,
        reason=reason,
        details=details,
        stage_reached="stage2_impl",
    ).model_dump(mode="json")


def _route(sentinel: dict[str, object], *, session_id: str = _RETRY_SESSION) -> None:
    """Route a worker result for the row, claiming it first when needed."""
    if load_dev_queue().tasks[0].status != QueueItemStatus.RUNNING:
        _claim()
    store = load_dev_queue()
    task = store.tasks[0]
    task.session_id = session_id
    status = sentinel["status"]
    assert isinstance(status, str)
    assert apply_staged_decision(task, status, sentinel, {ACME: get_client(ACME)})
    save_dev_queue(store)


def _worker_context(park: RecoveryPark) -> dict[str, object]:
    path = park.worktree / ".claude" / "cw-context.json"
    context: dict[str, object] = json.loads(path.read_text(encoding="utf-8"))
    metadata = context["queue_metadata"]
    assert isinstance(metadata, dict)
    return metadata


def _finish_worker(park: RecoveryPark, result: dict[str, object]) -> str:
    """End the row's spawned session with *result*; return its id."""
    session_id = park.row().session_id
    assert session_id is not None
    state = load_state()
    session = next(s for s in state.sessions if s.id == session_id)
    session.status = SessionStatus.COMPLETED
    session.claude_session_id = PARK_CLAUDE_SESSION
    session.last_result = result
    save_state(state)
    return session_id


def _review_returned_plan(park: RecoveryPark) -> str:
    """The planner writes a new plan and both stations read it."""
    plan = (
        "<!-- plan-spec-reviewed: 2026-12-01 v2 -->\n"
        "<!-- plan-soundness-reviewed: 2026-12-01 v1 -->\n\n"
        + _plan_text([RECOVERY_FENCE])
    )
    (park.worktree / ".cw" / "plan.md").write_text(plan, encoding="utf-8")
    hold = park.row().plan_hold
    assert hold is not None
    harness = PlanStationHarness(park.worktree, plan=plan, since=hold.applied_at)
    harness.spawn(PLAN_REVIEWER, "a1")
    harness.spawn(PLAN_SOUNDNESS_REVIEWER, "a2")
    return plan


class TestNativePath:
    def test_replan_sign_drift_bind_merge_retry_claim(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park(signed=False)
        recover_park(park, mock_native_daemon, _REPLAN)

        assert _spawn(mock_native_daemon).spawned
        plan_metadata = _worker_context(park)
        plan_return = plan_metadata["plan_return"]
        assert isinstance(plan_return, dict)
        assert plan_return["head_sha"] == park.head
        assert plan_return["park_extra_files"] == park.extras
        assert plan_metadata["scope_retry"] is None
        _review_returned_plan(park)
        complete: dict[str, object] = {
            "ticket_id": ACME_TICKET,
            "status": "stage_complete",
            "stage_reached": "stage1_plan",
            "scope": {"tier": "small"},
        }
        planner = _finish_worker(park, complete)
        _route(complete, session_id=planner)
        # The next tick settles the adoption pin after a worker's exit.
        park.edit_row(adopted_repin_due=False)

        approved = approve_ticket(ACME_TICKET, ACME, signer="octo")

        assert approved["to_stage"] == "impl"
        signature = park.row().plan_signature
        assert signature is not None
        assert signature.scope_policy is not None

        assert _spawn(mock_native_daemon).spawned
        assert _worker_context(park)["scope_retry"] is None
        drift = _sentinel(park, drift_details(park.extras), reason="plan_scope_drift")
        implementer = _finish_worker(park, drift)
        _route(drift, session_id=implementer)
        assert park.row().blocked_reason == "plan_scope_drift"
        # The next tick settles the adoption pin after a worker's exit.
        park.edit_row(adopted_repin_due=False)

        park.bind()
        tip = park.merge_blocker()
        assert recover_park(park, mock_native_daemon, _RETRY).outcome == "applied"
        claimed = park.row()
        assert (claimed.session_id, claimed.completed_at) == (None, None)
        assert claimed.park_blocker_digest is None

        assert _spawn(mock_native_daemon).spawned

        receipt = _receipt(park)
        metadata = _worker_context(park)
        assert metadata["scope_retry"] == {
            "transition_id": receipt.transition_id,
            "head_sha": park.head,
            "base_branch": "main",
            "bound_base_oid": park.base,
            "proof_base_oid": tip,
        }
        assert metadata["plan_return"] is None
        assert open_retry(park.row()) is not None
        assert len(mock_native_daemon.spawn_calls) == 3

    def test_a_squashed_blocker_leaves_replan(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker(squash=True)
        branch = git_in(park.repo, "rev-parse", f"origin/{RECOVERY_BRANCH}")
        snapshot = park.snapshot()

        assert snapshot.refusal(_REPLAN) is None
        with pytest.raises(Exception, match="scope_still_exceeded"):
            recover_park(park, mock_native_daemon, _RETRY)
        assert recover_park(park, mock_native_daemon, _REPLAN).outcome == "applied"
        assert git_in(park.repo, "rev-parse", f"origin/{RECOVERY_BRANCH}") == branch


# -- divergence and unreadable facts at claim ----------------------------------


def _live(**overrides: object) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        park.script_adopted_pr(**overrides)

    return _mutate


def _row_edit(**fields: object) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        park.edit_row(**fields)

    return _mutate


def _session_edit(**fields: object) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        park.edit_session(**fields)

    return _mutate


def _proof_edit(**fields: object) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        receipt = _receipt(park)
        assert receipt.proof is not None
        proof = receipt.proof.model_copy(update=fields)
        park.edit_row(scope_recoveries=[receipt.model_copy(update={"proof": proof})])

    return _mutate


def _signature_edit(**fields: object) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        signature = park.row().plan_signature
        assert signature is not None
        park.edit_row(plan_signature=signature.model_copy(update=fields))

    return _mutate


def _git(*args: str) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        git_in(park.worktree, *args)

    return _mutate


def _write(relpath: str, text: str) -> Callable[[RecoveryPark], None]:
    def _mutate(park: RecoveryPark) -> None:
        (park.worktree / relpath).write_text(text, encoding="utf-8")

    return _mutate


def _base_moved(park: RecoveryPark) -> None:
    park.script_base(_OTHER)


def _row_recreated(park: RecoveryPark) -> None:
    park.edit_row(created_at=datetime(2026, 11, 2, 0, 0, 1, tzinfo=UTC))


def _peer_row(park: RecoveryPark) -> None:
    store = load_dev_queue()
    store.tasks.append(
        make_task(
            ticket_id=_OTHER_TICKET,
            adopted_pr_url=RECOVERY_PR_URL,
            status=QueueItemStatus.BLOCKED_ON_USER,
        )
    )
    save_dev_queue(store)


def _foreign_grant(park: RecoveryPark) -> None:
    row = park.row()
    grant = make_grant(
        client=ACME,
        ticket_id=ACME_TICKET,
        row_created_at=row.created_at,
        plan_fingerprint=row.plan_approved_fingerprint,
        paths=["src/outside.py"],
    )
    park.edit_row(scope_grants=[grant])


def _review_policy_changed(park: RecoveryPark) -> None:
    _client_extra(park, {"review": {"convergence": "clean"}})


_DIVERGENCES = [
    pytest.param(_base_moved, "base_moved", id="origin-base"),
    pytest.param(_live(headRefOid=_OTHER), "stale_head", id="live-head"),
    pytest.param(_live(baseRefName="release"), "base_moved", id="live-base-name"),
    pytest.param(_live(state="CLOSED"), "park_changed", id="pr-closed"),
    pytest.param(_row_edit(adopted_head_sha=_OTHER), "stale_head", id="pin"),
    pytest.param(_row_edit(base_branch="release"), "base_moved", id="row-base-name"),
    pytest.param(
        _row_edit(worktree_path=Path("/elsewhere")),
        "worktree_mismatch",
        id="row-worktree",
    ),
    pytest.param(
        _git("commit", "-q", "--allow-empty", "-m", "local"),
        "stale_head",
        id="local-head",
    ),
    pytest.param(
        _git("checkout", "-q", "-b", "other"), "worktree_mismatch", id="branch"
    ),
    pytest.param(
        _git("checkout", "-q", "--detach"), "worktree_mismatch", id="detached"
    ),
    pytest.param(_write(".cw/plan.md", "# Plan\n"), "plan_changed", id="plan-bytes"),
    pytest.param(_row_edit(plan_signature=None), "plan_changed", id="unsigned"),
    pytest.param(
        _signature_edit(worktree="/elsewhere"),
        "worktree_mismatch",
        id="signed-worktree",
    ),
    pytest.param(_review_policy_changed, "policy_changed", id="review-policy"),
    pytest.param(
        _write("pyproject.toml", "[tool.cw.scope_conformance]\nabs_floor = 90\n"),
        "policy_changed",
        id="scope-policy",
    ),
    pytest.param(_foreign_grant, "prior_grant", id="grants"),
    pytest.param(_row_recreated, "owner_changed", id="row-recreated"),
    pytest.param(_peer_row, "ownership_unproven", id="peer-row"),
    pytest.param(
        _session_edit(last_result=None), "ownership_unproven", id="session-result"
    ),
    pytest.param(
        _session_edit(status=SessionStatus.ACTIVE),
        "session_not_terminal",
        id="session-live",
    ),
    pytest.param(
        _session_edit(worktree_path=Path("/elsewhere")),
        "worktree_mismatch",
        id="session-worktree",
    ),
    pytest.param(None, "scope_still_exceeded", id="verdict"),
]


class TestDispatchDivergence:
    @pytest.mark.parametrize(("mutate", "reason"), _DIVERGENCES)
    def test_a_differing_value_invalidates_and_restores_the_park(
        self,
        retried: RecoveryPark,
        caplog: pytest.LogCaptureFixture,
        mutate: Callable[[RecoveryPark], None] | None,
        reason: str,
    ) -> None:
        # With the park's own base as the fork, the upstream files stay extras.
        (mutate or _proof_edit(proof_fork_oid=retried.base))(retried)

        with caplog.at_level(logging.WARNING, logger="cw.dispatch"):
            outcome = _gate()

        assert outcome is not None
        assert (outcome.capability_parked, outcome.spawn_error) == (True, False)
        assert outcome.error == reason
        row = retried.row()
        assert (row.status, row.stage) == (QueueItemStatus.BLOCKED_ON_USER, Stage.IMPL)
        assert (row.blocked_reason, row.disposition) == ("plan_scope_drift", None)
        receipt = _receipt(retried)
        assert (receipt.state, receipt.closed_reason) == ("invalidated", reason)
        assert receipt.restored_parked_at == row.completed_at
        assert row.park_blocker_digest == receipt.blocker_digest
        assert _pages() == [
            (
                "scope_retry_stale",
                f"{reason}: retry proof no longer holds; re-read cw dev-queue show",
            )
        ]
        assert (
            f"scope_retry_invalidated: ticket={ACME_TICKET} client={ACME}"
            f" reason={reason}" in caplog.messages
        )

    def test_one_differing_value_wins_over_a_failed_read(
        self, retried: RecoveryPark
    ) -> None:
        retried.gh.reply("api", _BASE_API, returncode=1)
        git_in(retried.worktree, "commit", "-q", "--allow-empty", "-m", "local")

        outcome = _gate()

        assert outcome is not None
        assert outcome.error == "stale_head"
        assert _receipt(retried).state == "invalidated"

    def test_a_diverged_claim_spawns_nothing(
        self,
        retried: RecoveryPark,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        retried.script_base(_OTHER)

        outcome = _spawn(mock_native_daemon)

        assert (outcome.spawned, outcome.capability_parked) == (False, True)
        assert mock_native_daemon.spawn_calls == []

    def test_an_unchanged_retry_passes_the_gate(self, retried: RecoveryPark) -> None:
        assert _gate() is None
        assert open_retry(retried.row()) is not None
        assert _pages() == []

    def test_a_receipt_without_a_proof_never_runs(self, retried: RecoveryPark) -> None:
        receipt = _receipt(retried).model_copy(update={"proof": None})

        check = check_open_retry(
            retried.row(),
            get_client(ACME),
            receipt,
            load_dev_queue().tasks,
            repo=RECOVERY_SLUG,
            meter=measure_installed_scope,
        )

        assert check == ("blocker_unverified", None)

    def test_a_claim_lost_before_the_verdict_writes_nothing(
        self, retried: RecoveryPark
    ) -> None:
        task = _claim()
        retried.script_base(_OTHER)
        save_dev_queue(load_dev_queue().model_copy(update={"tasks": []}))

        outcome = hold_unready_scope_recovery(task, get_client(ACME))

        assert outcome is not None
        assert load_dev_queue().tasks == []
        assert _pages() == []


def _gh_pr_fails(park: RecoveryPark) -> None:
    park.gh.reply("pr", "view", RECOVERY_PR_URL, returncode=1)


def _base_fails(park: RecoveryPark) -> None:
    park.gh.reply("api", _BASE_API, returncode=1)


def _sessions_gone(park: RecoveryPark) -> None:
    save_state(load_state().model_copy(update={"sessions": []}))


def _plan_gone(park: RecoveryPark) -> None:
    (park.worktree / ".cw" / "plan.md").unlink()


def _gate_script_gone(park: RecoveryPark) -> None:
    (Path.home() / ".claude/scripts/check_plan_scope_conformance.py").unlink()


def _git_broken(park: RecoveryPark) -> None:
    (park.worktree / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")


_UNREADABLE = [
    pytest.param(_gh_pr_fails, "head_unavailable", id="pull-request"),
    pytest.param(_base_fails, "base_unavailable", id="origin-base"),
    pytest.param(_sessions_gone, "session_unreadable", id="session-record"),
    pytest.param(_plan_gone, "plan_unreadable", id="plan"),
    pytest.param(_gate_script_gone, "scope_gate_unavailable", id="gate-script"),
    pytest.param(_git_broken, "worktree_unreadable", id="worktree"),
    pytest.param(_proof_edit(proof_fork_oid="0" * 40), "diff_unreadable", id="diff"),
]


def _assert_deferred(park: RecoveryPark, before: TicketTask, reason: str) -> None:
    """The claim was released: authority open, nothing charged or paged."""
    row = park.row()
    assert (row.status, row.session_id) == (QueueItemStatus.PENDING, None)
    assert row.attempts == before.attempts
    assert row.unproductive_attempts == before.unproductive_attempts
    assert row.spawn_error_count == 0
    assert row.next_eligible_at is not None
    wait = row.next_eligible_at - datetime.now(UTC)
    assert timedelta(seconds=50) < wait <= timedelta(seconds=60)
    receipt = _receipt(park)
    assert (receipt.state, receipt.unverified_boundary) == ("pending", "dispatch")
    assert receipt.unverified_since is not None
    assert _pages() == []
    [tick] = events_of(OrchestratorEventType.DISPATCH_TICK)
    assert tick.payload == {
        "client": ACME,
        "claimed": 0,
        "skip_reason": "scope_retry_unverified",
        "ticket_id": ACME_TICKET,
    }


class TestDispatchUnreadable:
    @pytest.mark.parametrize(("mutate", "reason"), _UNREADABLE)
    def test_a_failed_read_keeps_authority_and_charges_nothing(
        self,
        retried: RecoveryPark,
        caplog: pytest.LogCaptureFixture,
        mutate: Callable[[RecoveryPark], None],
        reason: str,
    ) -> None:
        before = retried.row()
        mutate(retried)

        with caplog.at_level(logging.WARNING, logger="cw.dispatch"):
            outcome = _gate()

        assert outcome is not None
        assert outcome.occupied is True
        assert (outcome.capability_parked, outcome.spawn_error) == (False, False)
        assert outcome.error == reason
        _assert_deferred(retried, before, reason)
        assert (
            f"scope_retry_deferred: ticket={ACME_TICKET} client={ACME}"
            f" reason={reason}" in caplog.messages
        )

    @pytest.mark.parametrize(
        ("name", "value", "reason"),
        [
            ("_resolve_repo_slug", None, "repository_unresolved"),
            ("measure_installed_scope", None, "scope_gate_unavailable"),
        ],
    )
    def test_an_unresolved_repo_or_silent_gate_defers(
        self,
        retried: RecoveryPark,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        value: None,
        reason: str,
    ) -> None:
        monkeypatch.setattr(f"{_GATE}.{name}", lambda *_a, **_kw: value)

        outcome = _gate()

        assert outcome is not None
        assert (outcome.occupied, outcome.error) == (True, reason)

    def test_a_git_that_cannot_run_defers(
        self, retried: RecoveryPark, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _timed_out(*_a: object, **_kw: object) -> None:
            msg = "git timed out"
            raise GitFailedError(msg)

        monkeypatch.setattr("cw.dev_queue.scope_retry_check.git_bounded", _timed_out)

        outcome = _gate()

        assert outcome is not None
        assert (outcome.occupied, outcome.error) == (True, "worktree_unreadable")

    def test_an_unreadable_claim_spawns_nothing(
        self,
        retried: RecoveryPark,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        _base_fails(retried)

        outcome = _spawn(mock_native_daemon)

        assert (outcome.spawned, outcome.occupied) == (False, True)
        assert mock_native_daemon.spawn_calls == []

    def test_a_claim_lost_before_deferral_writes_nothing(
        self, retried: RecoveryPark
    ) -> None:
        task = _claim()
        _base_fails(retried)
        save_dev_queue(load_dev_queue().model_copy(update={"tasks": []}))

        outcome = hold_unready_scope_recovery(task, get_client(ACME))

        assert outcome is not None
        assert outcome.occupied is True
        assert load_dev_queue().tasks == []


# -- claim ownership ------------------------------------------------------------


class TestClaimOwnership:
    def test_an_archived_record_is_judged_by_the_same_clauses(
        self, retried: RecoveryPark
    ) -> None:
        store = load_dev_queue()
        save_dev_queue(store.model_copy(update={"tasks": []}))
        assert prune_sessions(before=datetime(2030, 1, 1, tzinfo=UTC)) is not None
        save_dev_queue(store)
        assert load_state().sessions == []

        assert _gate() is None

    def test_a_missing_record_pages_with_the_cancel_exit(
        self, retried: RecoveryPark
    ) -> None:
        _sessions_gone(retried)

        with freeze_time(_T0) as clock:
            _gate()
            clock.move_to(_T0 + timedelta(minutes=15))
            _gate()

        [(status, breadcrumbs)] = _pages()
        assert status == "scope_retry_unverified"
        assert isinstance(breadcrumbs, str)
        assert breadcrumbs.endswith(
            f"end the retry with `cw dev-queue cancel {ACME_TICKET} -c {ACME}`"
        )
        assert open_retry(retried.row()) is not None


# -- the unverified streak -------------------------------------------------------


def _page_text(since: datetime, reason: str) -> str:
    return (
        f"retry of {ACME_TICKET} unverified since {since.isoformat()} ({reason});"
        " nothing is written. Restore the unreadable source (origin or gh access,"
        f" the gate script, the plan or the session record) for {ACME}; dispatch"
        " re-checks automatically, or end the retry with"
        f" `cw dev-queue cancel {ACME_TICKET} -c {ACME}`"
    )


_UNREADABLE_REPORT = "scope_retry_unreadable: git ls-remote origin failed"


class TestUnverifiedStreak:
    def test_pages_once_after_fifteen_minutes(self, retried: RecoveryPark) -> None:
        _base_fails(retried)
        with freeze_time(_T0) as clock:
            _gate()
            clock.move_to(_T0 + timedelta(minutes=14, seconds=59))
            _gate()
            assert _pages() == []
            clock.move_to(_T0 + timedelta(minutes=16))
            _gate()
            clock.move_to(_T0 + timedelta(minutes=40))
            _gate()

        assert _pages() == [
            ("scope_retry_unverified", _page_text(_T0, "base_unavailable"))
        ]
        since, boundary, reported = _streak(retried)
        assert (since, boundary) == (_T0, "dispatch")
        assert reported == _T0 + timedelta(minutes=16)

    @pytest.mark.parametrize("loss", ["spawn_error", "lost_worker"])
    def test_a_successful_check_ends_a_dispatch_streak(
        self, retried: RecoveryPark, loss: str
    ) -> None:
        with freeze_time(_T0) as clock:
            _base_fails(retried)
            _gate()
            retried.script_base(_receipt_base(retried))
            clock.move_to(_T0 + timedelta(minutes=2))
            assert _gate() is None
            assert _streak(retried) == (None, None, None)
            _lose_claim(retried, loss)
            _base_fails(retried)
            later = _T0 + timedelta(minutes=20)
            clock.move_to(later)
            _gate()
            assert _pages() == []
            clock.move_to(later + timedelta(minutes=15))
            _gate()

        assert _pages() == [
            ("scope_retry_unverified", _page_text(later, "base_unavailable"))
        ]

    @pytest.mark.parametrize("loss", ["spawn_error", "lost_worker"])
    def test_a_worker_streak_survives_everything_before_the_boundary(
        self, retried: RecoveryPark, loss: str
    ) -> None:
        report = _sentinel(retried, _UNREADABLE_REPORT)
        with freeze_time(_T0) as clock:
            _route(report)
            clock.move_to(_T0 + timedelta(minutes=2))
            assert _gate() is None
            _lose_claim(retried, loss)
            clock.move_to(_T0 + timedelta(minutes=4))
            _base_fails(retried)
            _gate()
            assert _streak(retried) == (_T0, "worker", None)
            retried.script_base(_receipt_base(retried))
            clock.move_to(_T0 + timedelta(minutes=15))
            _route(report)
            clock.move_to(_T0 + timedelta(minutes=30))
            _route(report)

        assert _pages() == [
            ("scope_retry_unverified", _page_text(_T0, _UNREADABLE_REPORT))
        ]

    def test_a_dispatch_streak_becomes_a_worker_streak(
        self, retried: RecoveryPark
    ) -> None:
        with freeze_time(_T0) as clock:
            _base_fails(retried)
            _gate()
            clock.move_to(_T0 + timedelta(minutes=2))
            _route(_sentinel(retried, _UNREADABLE_REPORT))

        assert _streak(retried) == (_T0, "worker", None)

    def test_an_ordinary_worker_result_ends_the_streak(
        self, retried: RecoveryPark
    ) -> None:
        _route(_sentinel(retried, _UNREADABLE_REPORT))

        retried.edit_row(next_eligible_at=None)
        _route(_sentinel(retried, "tests failed"))

        assert _streak(retried) == (None, None, None)
        assert open_retry(retried.row()) is not None

    @pytest.mark.parametrize("close", ["settle", "regress", "cancel", "drift"])
    def test_every_close_ends_the_streak(
        self,
        retried: RecoveryPark,
        mock_native_daemon: FakeNativeDaemonClient,
        close: str,
    ) -> None:
        _route(_sentinel(retried, _UNREADABLE_REPORT))
        retried.edit_row(next_eligible_at=None)

        _close_retry(retried, mock_native_daemon, close)

        expected = {
            "settle": ("settled", None),
            "regress": ("invalidated", "regressed"),
            "cancel": ("invalidated", "cancelled"),
            "drift": ("invalidated", "superseded"),
        }[close]
        receipt = _receipt(retried)
        assert (receipt.state, receipt.closed_reason) == expected
        assert _streak(retried) == (None, None, None)
        assert open_retry(retried.row()) is None

    def test_a_row_without_an_open_retry_is_untouched(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        row = park.row()
        before = row.model_copy(deep=True)

        defer_unverified_retry(row, "base_unavailable", boundary="dispatch")
        invalidate_open_scope_retry(row, "base_moved")
        invalidate_scope_retry(row, "base_moved", hot_session=None)

        assert row == before
        assert _pages() == []


def _receipt_base(park: RecoveryPark) -> str:
    proof = _receipt(park).proof
    assert proof is not None
    return proof.proof_base_oid


def _lose_claim(park: RecoveryPark, loss: str) -> None:
    """Return a claimed row to PENDING as a spawn error or lost worker does."""
    row = park.row()
    _revert_claimed_task_to_pending(
        ACME,
        ACME_TICKET,
        stamp_backoff=loss == "spawn_error",
        created_at=row.created_at,
    )
    # Backoff over, and the next tick settled the adoption pin.
    park.edit_row(next_eligible_at=None, adopted_repin_due=False)


def _close_retry(
    park: RecoveryPark, daemon: FakeNativeDaemonClient, close: str
) -> None:
    if close == "cancel":
        cancel_ticket(ACME_TICKET, ACME)
        return
    if close == "drift":
        _route(_sentinel(park, drift_details(park.extras), reason="plan_scope_drift"))
        return
    store = load_dev_queue()
    if close == "settle":
        enter_stage(store.tasks[0], Stage.REVIEW)
        save_dev_queue(store)
        return
    store.tasks[0].status = QueueItemStatus.BLOCKED_ON_USER
    save_dev_queue(store)
    requeue_ticket(ACME_TICKET, ACME, "plan", allow_regress=True, native_daemon=daemon)


# -- the worker boundary ---------------------------------------------------------


class TestWorkerBoundary:
    def test_a_stale_report_invalidates_and_restores_the_park(
        self, retried: RecoveryPark
    ) -> None:
        _route(_sentinel(retried, "scope_retry_stale: origin moved"))

        row = retried.row()
        assert (row.status, row.blocked_reason) == (
            QueueItemStatus.BLOCKED_ON_USER,
            "plan_scope_drift",
        )
        assert row.session_id == RECOVERY_SESSION
        receipt = _receipt(retried)
        assert (receipt.state, receipt.closed_reason) == (
            "invalidated",
            "worker_boundary",
        )
        assert _pages() == [
            (
                "scope_retry_stale",
                "worker_boundary: retry proof no longer holds; re-read cw"
                " dev-queue show",
            )
        ]

    def test_an_unreadable_report_requeues_uncharged(
        self, retried: RecoveryPark
    ) -> None:
        before = retried.row()
        _claim()
        retried.edit_row(stage_base_ref=_OTHER)

        _route(_sentinel(retried, _UNREADABLE_REPORT))

        row = retried.row()
        assert (row.status, row.session_id) == (QueueItemStatus.PENDING, None)
        assert row.stage_base_ref is None
        assert row.attempts == before.attempts
        assert row.unproductive_attempts == before.unproductive_attempts
        assert row.next_eligible_at is not None
        wait = row.next_eligible_at - datetime.now(UTC)
        assert timedelta(seconds=50) < wait <= timedelta(seconds=60)
        assert _streak(retried)[1] == "worker"
        assert open_retry(row) is not None
        assert _pages() == []

    @pytest.mark.parametrize(
        ("reason", "details"),
        [
            ("impl_failed", "tests failed"),
            ("agent_block", "scope_retry_stale: not the boundary check"),
        ],
    )
    def test_an_ordinary_block_keeps_authority_and_reverifies(
        self,
        retried: RecoveryPark,
        mock_native_daemon: FakeNativeDaemonClient,
        reason: str,
        details: str,
    ) -> None:
        _route(_sentinel(retried, details, reason=reason))
        assert retried.row().status == QueueItemStatus.BLOCKED_ON_USER
        assert open_retry(retried.row()) is not None

        requeue_ticket(ACME_TICKET, ACME, native_daemon=mock_native_daemon)
        retried.edit_row(adopted_repin_due=False)
        retried.script_adopted_pr(headRefOid=_OTHER)

        outcome = _gate()

        assert outcome is not None
        assert outcome.error == "stale_head"

    def test_the_base_moves_after_dispatch_passed(self, retried: RecoveryPark) -> None:
        assert _gate() is None

        _route(_sentinel(retried, "scope_retry_stale: origin refs/heads/main"))

        assert _receipt(retried).closed_reason == "worker_boundary"

    def test_a_boundary_report_without_a_retry_is_an_ordinary_block(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        sentinel = _sentinel(park, "scope_retry_stale: no retry")
        row = park.row()
        row.status = QueueItemStatus.RUNNING

        assert route_retry_boundary_block(row, "blocked", sentinel["blocker"]) is False
        assert route_retry_boundary_block(row, "blocked", None) is False


# -- capability parks and replay -------------------------------------------------


class TestAuthorityAcrossParks:
    def test_a_codex_capability_park_keeps_authority(
        self,
        retried: RecoveryPark,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        _client_extra(retried, executor_backend_extra("impl", "codex"))
        probe = "cw.dispatch.claim.preflight_reach._cached_codex_capability_diagnosis"
        monkeypatch.setattr(
            probe,
            lambda: CodexCapabilityDiagnosis("codex_cli_missing", "no codex"),
        )

        parked = preflight_before_spawn(_claim(), get_client(ACME))

        assert parked is not None
        assert retried.row().disposition == "codex_cli_missing"
        assert open_retry(retried.row()) is not None
        requeue_ticket(ACME_TICKET, ACME, native_daemon=mock_native_daemon)
        retried.edit_row(adopted_repin_due=False)
        monkeypatch.setattr(probe, lambda: CodexCapabilityDiagnosis(None, ""))
        assert preflight_before_spawn(_claim(), get_client(ACME)) is None

    def test_a_backend_change_parks_and_restoring_it_reverifies(
        self,
        retried: RecoveryPark,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        _client_extra(retried, executor_backend_extra("impl", "opencode"))

        outcome = _gate()

        assert outcome is not None
        assert (outcome.capability_parked, outcome.spawn_error) == (True, False)
        row = retried.row()
        assert row.disposition == "backend_unsupported"
        assert open_retry(row) is not None
        assert _pages() == [
            (
                "backend_unsupported",
                "impl cannot run on this lane (opencode); restore the stage on"
                f" claude-native or codex, then cw dev-queue requeue {ACME_TICKET}"
                f" -c {ACME}",
            )
        ]
        _client_extra(retried, {})
        requeue_ticket(ACME_TICKET, ACME, native_daemon=mock_native_daemon)
        retried.edit_row(adopted_repin_due=False)
        assert _gate() is None

    def test_a_superseded_open_retry_replays_as_invalidated(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        request = park.request(_RETRY)
        recover_park(park, mock_native_daemon, request=request)
        _close_retry(park, mock_native_daemon, "drift")

        result = recover_park(park, mock_native_daemon, request=request)

        assert (result.outcome, result.stale_reason) == ("stale", "retry_invalidated")
        assert result.receipt.closed_reason == "superseded"


# -- restored parks ---------------------------------------------------------------


def _invalidated(park: RecoveryPark, daemon: FakeNativeDaemonClient) -> RecoveryRequest:
    """Retry *park*, then invalidate it at claim; return the applied request."""
    park.bind()
    park.merge_blocker()
    request = park.request(_RETRY)
    recover_park(park, daemon, request=request)
    return request


def _diverge_at_claim(park: RecoveryPark) -> None:
    park.script_base(_OTHER)
    outcome = _gate()
    assert outcome is not None
    # The next tick settles the adoption pin the claim's exit flagged.
    park.edit_row(adopted_repin_due=False)


def _decision() -> ScopeDecisionView:
    view = build_ticket_view(
        ACME_TICKET, ACME, now=datetime.now(UTC), sources=ViewSources()
    )
    assert view.scope_decision is not None
    return view.scope_decision


def _assert_only_show(park: RecoveryPark) -> None:
    [command] = next_commands(park.row(), session=None)
    assert command.command == f"cw dev-queue show {ACME_TICKET} -c {ACME} --json"
    assert "cw dev-queue remove" in command.purpose


def _other_ticket_is_claimed(daemon: FakeNativeDaemonClient) -> None:
    """A lane capped at one session still claims a second ticket."""
    store = load_dev_queue()
    store.tasks.append(
        make_task(
            ticket_id=_OTHER_TICKET,
            status=QueueItemStatus.PENDING,
            stage=Stage.IMPL,
            branch="topic/second",
        )
    )
    save_dev_queue(store)
    statuses = {s.id: s.status for s in load_state().sessions}
    assert not occupies_lane_slot(store.tasks[0], session_statuses=statuses)
    config = OrchestratorConfig(
        tick_interval_seconds=30, per_client_max_parallel={ACME: 1}
    )

    dispatch_tick(config=config, native_daemon=daemon, auto_ff=False)

    other = next(t for t in load_dev_queue().tasks if t.ticket_id == _OTHER_TICKET)
    assert other.status == QueueItemStatus.RUNNING


class TestRestoredPark:
    def test_a_terminal_session_keeps_the_guarded_grant(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        write_confirm_ledger(park.worktree, park.head, ticket_id=ACME_TICKET)
        request = _invalidated(park, mock_native_daemon)
        _diverge_at_claim(park)
        assert park.row().session_id == RECOVERY_SESSION
        replay = recover_park(park, mock_native_daemon, request=request)
        assert (replay.outcome, replay.stale_reason) == ("stale", "retry_invalidated")
        # The old binding names the earlier episode.
        assert park.snapshot().refusal(_RETRY) == "blocker_unrecorded"

        decision = _decision()

        assert decision.park_token is not None
        assert decision.next_action.startswith(
            f"cw dev-queue approve {ACME_TICKET} -c {ACME} --scope-drift "
        )
        assert decision.next_action.endswith(
            f"--expected-head {park.head} --expected-park {decision.park_token}"
        )
        assert decision.recovery is not None
        assert [a.action for a in decision.recovery.actions] == [_REPLAN]
        _assert_only_show(park)
        monkeypatch.setattr(
            "cw.cli.dev_queue.approve.client_repo_slug", lambda _c: RECOVERY_SLUG
        )
        granted = CliRunner().invoke(main, decision.next_action.split()[1:])
        assert granted.exit_code == 0, granted.output
        assert park.row().status == QueueItemStatus.PENDING

    def test_only_a_fresh_binding_reopens_retry(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        _invalidated(park, mock_native_daemon)
        _diverge_at_claim(park)

        park.bind()

        assert park.snapshot().refusal(_RETRY) is None

    def test_a_terminal_session_frees_the_lane(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        _invalidated(park, mock_native_daemon)
        _diverge_at_claim(park)

        _assert_only_show(park)
        _other_ticket_is_claimed(mock_native_daemon)

    def test_an_archived_session_offers_replan_only(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        _invalidated(park, mock_native_daemon)
        store = load_dev_queue()
        save_dev_queue(store.model_copy(update={"tasks": []}))
        assert prune_sessions(before=datetime(2030, 1, 1, tzinfo=UTC)) is not None
        save_dev_queue(store)
        _diverge_at_claim(park)
        assert park.row().session_id is None

        decision = _decision()

        assert decision.next_action == (
            f"cw dev-queue show {ACME_TICKET} -c {ACME} --json"
        )
        assert decision.park_token is None
        assert decision.recovery is not None
        assert [a.action for a in decision.recovery.actions] == [_REPLAN]
        _assert_only_show(park)
        _other_ticket_is_claimed(mock_native_daemon)
        assert recover_park(park, mock_native_daemon, _REPLAN).outcome == "applied"

    def test_a_missing_session_names_the_remove_exit(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        _invalidated(park, mock_native_daemon)
        _sessions_gone(park)
        _diverge_at_claim(park)
        assert park.row().session_id is None

        decision = _decision()

        assert decision.recovery is None
        assert decision.park_token is None
        assert decision.next_action == (
            f"cw dev-queue show {ACME_TICKET} -c {ACME} --json"
        )
        assert _pages() == [
            (
                "scope_retry_stale",
                "base_moved: retry proof no longer holds; re-read cw dev-queue"
                " show; the park has no session record, so neither a recovery nor"
                f" a grant applies: cw dev-queue remove {ACME_TICKET} -c {ACME},"
                " then re-adopt the PR",
            )
        ]
        _assert_only_show(park)
        _other_ticket_is_claimed(mock_native_daemon)

    def test_a_live_original_session_is_not_bound(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        _invalidated(park, mock_native_daemon)
        park.edit_session(status=SessionStatus.ACTIVE)
        _diverge_at_claim(park)

        assert park.row().session_id is None
        assert park.snapshot().base_refusal == "session_not_terminal"

    def test_an_unreadable_state_binds_no_session(
        self,
        retried: RecoveryPark,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _broken() -> object:
            msg = "state unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.dispatch.scope_retry.load_state", _broken)
        _route(_sentinel(retried, "scope_retry_stale: moved"))

        assert retried.row().session_id is None
        assert _receipt(retried).state == "invalidated"


class TestHeldPlanAndArchive:
    def test_a_claim_finishes_a_pending_archive(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        recover_park(park, mock_native_daemon, _REPLAN)
        _reopen_archive(park)

        assert _gate() is None

        assert _receipt(park).state == "settled"

    def test_a_blocked_archive_parks_then_the_next_claim_finishes_it(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        recover_park(park, mock_native_daemon, _REPLAN)
        _reopen_archive(park)
        (park.worktree / ".cw" / "plan.md").write_text("stray", encoding="utf-8")

        outcome = _gate()

        assert outcome is not None
        assert (outcome.capability_parked, outcome.spawn_error) == (True, False)
        row = park.row()
        assert row.disposition == "scope_archive_incomplete"
        assert _receipt(park).state == "pending"
        assert _pages() == [
            (
                "scope_archive_incomplete",
                "archive incomplete (plan.md: both the file and its archived copy"
                " exist); resolve it, then re-run the recovery command",
            )
        ]
        (park.worktree / ".cw" / "plan.md").unlink()
        requeue_ticket(ACME_TICKET, ACME, native_daemon=mock_native_daemon)
        park.edit_row(adopted_repin_due=False)
        assert _gate() is None
        assert _receipt(park).state == "settled"

    def test_a_claim_lost_before_the_archive_spawns_nothing(
        self,
        make_park: Callable[..., RecoveryPark],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        recover_park(park, mock_native_daemon, _REPLAN)
        _reopen_archive(park)
        task = _claim()
        save_dev_queue(load_dev_queue().model_copy(update={"tasks": []}))

        outcome = hold_unready_scope_recovery(task, get_client(ACME))

        assert outcome is not None
        assert (outcome.occupied, outcome.error) == (True, "claim_lost")


def _reopen_archive(park: RecoveryPark) -> None:
    """Leave the applied replan's receipt pending, as a crash before settle would."""
    receipt = _receipt(park).model_copy(update={"state": "pending"})
    park.edit_row(scope_recoveries=[receipt])
