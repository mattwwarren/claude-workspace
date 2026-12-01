"""Eligibility, replay, transitions and binding of scope drift recovery (#4042).

Drives the library seams on a real adopted park: a repository with a bare
origin, the parking session's worktree, the signed plan, the installed scope
gate and a scripted ``gh``.
"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import TYPE_CHECKING

import pytest

from cw.config import dev_queue_file, get_client, load_state, save_state, state_file
from cw.dev_queue import (
    approve_scope_drift_ticket,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
)
from cw.dev_queue.lifecycle import transition_task_status
from cw.dev_queue.merge_prerequisites import remove_prerequisite
from cw.dev_queue.scope_drift_guard import (
    ScopeGrantExpectation,
    ScopeGrantNotAppliedError,
    park_worktree,
)
from cw.dev_queue.scope_recovery import (
    RecoveryRequest,
    lookup_replay,
    record_scope_blocker,
    recover_plan_scope_drift,
)
from cw.dev_queue.scope_recovery_snapshot import recovery_snapshot
from cw.dev_queue.scope_recovery_state import (
    ARCHIVE_NAMES,
    ScopeRecoveryNotAppliedError,
    archive_manifest,
    episode_owner_matches,
    file_digest,
    finish_scope_archive,
    is_recovery_park_token,
    load_park_session,
    park_episode,
    session_blocker_digest,
)
from cw.dev_queue.stage_entry import enter_stage
from cw.dispatch import apply_staged_decision
from cw.exceptions import ApproveGateError, CwError, RequeueLiveSessionError
from cw.models import (
    DEFAULT_LANE,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
)
from cw.models.pr_ref import PrRef
from cw.models.review_feedback import ReviewFeedback
from cw.models.scope_recovery import blocker_digest, open_retry
from cw.scope_recovery_facts import read_recovery_facts
from cw.session_retention import prune_sessions
from cw.stage_verification.impl_gates import measure_installed_scope
from tests._clients_yaml import ClientSpec, executor_backend_extra, write_clients_yaml
from tests._shared.git_repos import git_in
from tests._shared.merge_prerequisite_builders import (
    claim_next,
    prerequisite_entry,
)
from tests._shared.scope_grant_builders import drift_details, make_grant
from tests._shared.scope_park_builders import (
    PARK_PARKED_AT,
    PARK_ROW_CREATED,
    RECOVERY_BLOCKER_NUMBER,
    RECOVERY_BRANCH,
    RECOVERY_FENCE,
    RECOVERY_PLAN,
    RECOVERY_PR_URL,
    RECOVERY_SESSION,
    RECOVERY_SLUG,
    RECOVERY_UPSTREAM,
    build_recovery_park,
    make_receipt,
)
from tests._ticket_view_helpers import ACME, ACME_TICKET, events_of, make_task

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from cw.dev_queue.scope_recovery import RecoveryResult
    from cw.dev_queue.scope_recovery_state import RecoveryFacts
    from cw.models import TicketTask
    from cw.models.scope_recovery import ScopeRecoveryAction
    from cw.native_daemon import FakeNativeDaemonClient
    from tests._shared.scope_park_builders import RecoveryPark

_REPLAN = "replan"
_RETRY = "retry-original-plan"
_OTHER_HEAD = "9" * 40


@pytest.fixture
def make_park(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., RecoveryPark]:
    def _make(**kwargs: object) -> RecoveryPark:
        return build_recovery_park(tmp_path, make_git_repo, monkeypatch, **kwargs)

    return _make


@pytest.fixture
def recover(mock_native_daemon: FakeNativeDaemonClient) -> Callable[..., object]:
    def _recover(
        park: RecoveryPark,
        action: ScopeRecoveryAction = _REPLAN,
        *,
        request: RecoveryRequest | None = None,
        read_facts: Callable[[TicketTask], RecoveryFacts] = read_recovery_facts,
        repo: str | None = RECOVERY_SLUG,
        bounded: bool = False,
    ) -> RecoveryResult:
        return recover_plan_scope_drift(
            ACME_TICKET,
            ACME,
            request or park.request(action),
            read_facts=read_facts,
            repo=repo,
            actor="octo",
            native_daemon=mock_native_daemon,
            meter=measure_installed_scope,
            bounded=bounded,
        )

    return _recover


def _refused(call: Callable[[], object]) -> ScopeRecoveryNotAppliedError:
    with pytest.raises(ScopeRecoveryNotAppliedError) as caught:
        call()
    return caught.value


def _cw_tree(worktree: Path) -> dict[str, bytes]:
    root = worktree / ".cw"
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.suffix != ".lock"
    }


def _unchanged(park: RecoveryPark, call: Callable[[], object]) -> str:
    """The refusal code of *call*, which must write neither queue nor ``.cw``."""
    queue, tree = dev_queue_file().read_bytes(), _cw_tree(park.worktree)
    reason = _refused(call).reason
    assert dev_queue_file().read_bytes() == queue
    assert _cw_tree(park.worktree) == tree
    assert events_of(OrchestratorEventType.TICKET_REQUEUED) == []
    return reason


def _feedback(head: str) -> ReviewFeedback:
    return ReviewFeedback(
        repo=RECOVERY_SLUG,
        pr_number=7,
        reviewed_sha=head,
        captured_at=PARK_ROW_CREATED,
        report="Cover the widget.",
    )


def _write_artifacts(worktree: Path) -> list[str]:
    """Every archivable entry beside the plan; return the manifest names."""
    cw_dir = worktree / ".cw"
    for name in ARCHIVE_NAMES:
        path = cw_dir / name
        if path.exists():
            continue
        if name.endswith((".json", ".md")):
            path.write_text(name, encoding="utf-8")
        else:
            path.mkdir()
            (path / "entry").write_text(name, encoding="utf-8")
    return list(ARCHIVE_NAMES)


def _archive_dir(park: RecoveryPark) -> Path:
    [receipt] = park.row().scope_recoveries
    return park.worktree / ".cw" / "archive" / f"scope-replan-{receipt.transition_id}"


def _assert_replan_receipt(
    park: RecoveryPark, row: TicketTask, request: RecoveryRequest
) -> None:
    """The receipt and hold a replan left for the park *row* it was applied to."""
    after = park.row()
    [receipt] = after.scope_recoveries
    assert after.plan_hold is not None
    assert after.plan_hold.transition_id == receipt.transition_id
    assert after.plan_hold.applied_at == receipt.applied_at
    assert after.plan_hold.signed_at is None
    assert receipt.state == "settled"
    assert (receipt.from_stage, receipt.to_stage) == (Stage.IMPL, Stage.PLAN)
    assert receipt.park_token == request.expected_park
    assert receipt.parked_at == row.completed_at
    assert receipt.session_id == RECOVERY_SESSION
    assert receipt.blocker_digest == row.park_blocker_digest
    assert (receipt.head_sha, receipt.actor) == (park.head, "octo")
    assert receipt.worktree == str(park.worktree)
    assert receipt.park_extra_files == park.extras
    assert receipt.proof is None
    replaced = receipt.replaced
    assert replaced is not None
    assert replaced.plan_signature == row.plan_signature
    assert replaced.plan_approved_fingerprint == row.plan_approved_fingerprint


def _assert_replan_archive(
    park: RecoveryPark, request: RecoveryRequest, names: list[str]
) -> None:
    """The moved files and the one event of an applied replan."""
    [receipt] = park.row().scope_recoveries
    assert receipt.archived is not None
    assert [entry.name for entry in receipt.archived] == names
    archive = _archive_dir(park)
    assert (archive / "plan.md").read_text(encoding="utf-8") == RECOVERY_PLAN
    assert sorted(p.name for p in archive.iterdir()) == sorted(names)
    assert not any((park.worktree / ".cw" / name).exists() for name in names)
    [event] = events_of(OrchestratorEventType.TICKET_REQUEUED)
    assert event.payload == {
        "ticket_id": ACME_TICKET,
        "client": ACME,
        "from_stage": "impl",
        "to_stage": "plan",
        "reason": "cli_recover_plan_scope_drift",
        "regressed": True,
        "action": "replan",
        "transition_id": receipt.transition_id,
        "head_sha": park.head,
        "pr_url": RECOVERY_PR_URL,
        "park_token": request.expected_park,
        "actor": "octo",
        "applied_at": receipt.applied_at.isoformat(),
        "granted_files": [],
        "archive_state": "settled",
        "archived": names,
    }
    assert receipt.event_recorded_at == event.created_at


class TestSnapshot:
    def test_signed_park_opens_replan_and_names_why_retry_waits(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()

        snapshot = park.snapshot()

        assert is_recovery_park_token(snapshot.token)
        assert snapshot.token == park.token()
        assert snapshot.base_refusal is None
        assert snapshot.refusal(_REPLAN) is None
        assert snapshot.refusal(_RETRY) == "blocker_unrecorded"
        assert snapshot.park_extra_files == park.extras
        assert snapshot.base_branch == "main"
        assert snapshot.owned is not None
        assert snapshot.owned.worktree == park.worktree
        assert snapshot.owned.session_id == RECOVERY_SESSION

    def test_legacy_park_can_replan_but_never_retry(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park(legacy=True)

        snapshot = park.snapshot()

        assert snapshot.refusal(_REPLAN) is None
        assert snapshot.refusal(_RETRY) == "plan_unsigned"

    def test_unreadable_park_paths_are_unknown_not_empty(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park(legacy=True)
        state = load_state()
        result = state.sessions[0].last_result
        assert result is not None
        result["blocker"]["details"] = "the diff grew"
        save_state(state)

        snapshot = park.snapshot()

        assert snapshot.park_extra_files is None
        assert snapshot.refusal(_REPLAN) is None

    @pytest.mark.parametrize(
        ("row", "reason"),
        [
            ({"adopted_pr_url": None}, "park_changed"),
            ({"disposition": "finalize_gate_held"}, "human_gate"),
            ({"stage": Stage.REVIEW}, "park_changed"),
            ({"adopted_head_sha": None}, "park_changed"),
            ({"completed_at": None}, "park_changed"),
            ({"pr_url": "https://github.com/example/widgets/pull/9"}, "park_changed"),
            ({"park_blocker_digest": "0" * 64}, "ownership_unproven"),
            ({"session_id": "sess-gone"}, "ownership_unproven"),
            ({"created_at": PARK_PARKED_AT}, "ownership_unproven"),
            ({"worktree_path": Path("/elsewhere")}, "ownership_unproven"),
            ({"completed_at": PARK_ROW_CREATED}, "ownership_unproven"),
            ({"fix_dispatch_session_id": "fix-1"}, "row_held"),
            ({"adopted_repin_due": True}, "pin_unsettled"),
        ],
    )
    def test_base_checks_refuse_both_actions(
        self,
        make_park: Callable[..., RecoveryPark],
        row: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park()
        park.edit_row(**row)

        snapshot = park.snapshot()

        assert snapshot.owned is None
        assert snapshot.base_refusal == reason
        assert snapshot.refusal(_REPLAN) == snapshot.refusal(_RETRY) == reason

    @pytest.mark.parametrize(
        ("session", "reason"),
        [
            ({"client": "other"}, "ownership_unproven"),
            ({"name": "acme/auto-dev/ACM-2"}, "ownership_unproven"),
            ({"started_at": datetime(2026, 1, 1, tzinfo=UTC)}, "ownership_unproven"),
            ({"started_at": datetime(2027, 1, 1, tzinfo=UTC)}, "ownership_unproven"),
            ({"last_result": None}, "ownership_unproven"),
            ({"status": SessionStatus.ACTIVE}, "session_not_terminal"),
        ],
    )
    def test_the_parking_session_must_prove_the_episode(
        self,
        make_park: Callable[..., RecoveryPark],
        session: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park()
        park.edit_session(**session)

        assert park.snapshot().base_refusal == reason

    @pytest.mark.parametrize(
        "peer",
        [
            {"ticket_id": ACME_TICKET},
            {"ticket_id": "ACM-2", "branch": RECOVERY_BRANCH},
            {
                "ticket_id": "ACM-2",
                "client": "other",
                "adopted_pr_url": RECOVERY_PR_URL,
            },
        ],
        ids=["same-ticket", "same-branch", "same-adopted-pr"],
    )
    def test_a_second_row_sharing_the_work_blocks_ownership(
        self, make_park: Callable[..., RecoveryPark], peer: dict[str, object]
    ) -> None:
        park = make_park()
        store = load_dev_queue()
        store.tasks.append(make_task(**peer))
        save_dev_queue(store)
        task = next(t for t in store.tasks if t.session_id == RECOVERY_SESSION)

        snapshot = recovery_snapshot(task, read_recovery_facts(task), store.tasks)

        assert snapshot.base_refusal == "ownership_unproven"
        assert park.row().ticket_id == ACME_TICKET

    @pytest.mark.parametrize(
        "peer",
        [
            {"ticket_id": ACME_TICKET, "status": QueueItemStatus.COMPLETED},
            {"ticket_id": ACME_TICKET, "client": "other"},
            {"ticket_id": "ACM-2", "branch": "topic/other"},
        ],
        ids=["terminal", "other-client", "unrelated"],
    )
    def test_unrelated_rows_do_not_block_ownership(
        self, make_park: Callable[..., RecoveryPark], peer: dict[str, object]
    ) -> None:
        make_park()
        store = load_dev_queue()
        task = store.tasks[0]
        store.tasks.append(
            make_task(**{"created_at": datetime(2026, 1, 1, tzinfo=UTC), **peer})
        )

        snapshot = recovery_snapshot(task, read_recovery_facts(task), store.tasks)

        assert snapshot.base_refusal is None

    def test_an_archived_session_allows_replan_only(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        store = load_dev_queue()
        task = store.tasks[0]
        save_dev_queue(store.model_copy(update={"tasks": []}))
        assert prune_sessions(before=datetime(2030, 1, 1, tzinfo=UTC)) is not None
        save_dev_queue(store)
        assert load_state().sessions == []

        snapshot = recovery_snapshot(task, read_recovery_facts(task), store.tasks)

        assert snapshot.refusal(_REPLAN) is None
        assert snapshot.refusal(_RETRY) == "session_pruned"
        assert _refused(park.bind).reason == "session_pruned"

    def test_unknown_client_is_a_changed_park(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        write_clients_yaml(ClientSpec("someone-else", park.repo))

        assert park.snapshot().base_refusal == "park_changed"

    @pytest.mark.parametrize(
        ("extra", "reason"),
        [
            (executor_backend_extra("plan", "opencode"), "backend_unsupported"),
            (executor_backend_extra("plan", "local"), "backend_unsupported"),
            ({"pipeline": {"stages": ["impl", "review"]}}, "stage_unavailable"),
        ],
        ids=["opencode", "local", "no-plan-stage"],
    )
    def test_replan_needs_a_lane_that_reviews_plans(
        self,
        make_park: Callable[..., RecoveryPark],
        extra: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park(client_extra=extra)

        assert park.snapshot().refusal(_REPLAN) == reason

    @pytest.mark.parametrize("target", [".cw", "plan.md", "plan-draft.md"])
    def test_a_linked_or_irregular_plan_path_refuses_replan(
        self, make_park: Callable[..., RecoveryPark], tmp_path: Path, target: str
    ) -> None:
        park = make_park()
        cw_dir = park.worktree / ".cw"
        if target == ".cw":
            cw_dir.rename(tmp_path / "moved")
            cw_dir.symlink_to(tmp_path / "moved")
        elif target == "plan.md":
            (cw_dir / target).rename(tmp_path / "moved.md")
            (cw_dir / target).symlink_to(tmp_path / "moved.md")
        else:
            (cw_dir / target).mkdir()

        assert park.snapshot().refusal(_REPLAN) == "plan_unreadable"

    def test_token_follows_the_plan_bytes_and_the_bindings(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        first = park.token()
        park.bind()
        bound = park.token()
        draft = park.worktree / ".cw" / "plan-draft.md"
        draft.write_text("draft", encoding="utf-8")
        drafted = park.token()
        draft.unlink()
        draft.symlink_to(park.worktree / ".cw" / "plan.md")

        assert len({first, bound, drafted, park.token()}) == 4

    def test_the_recovery_token_is_no_grant_token(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()

        @contextmanager
        def _held(_task: TicketTask) -> Iterator[Callable[[], None]]:
            yield lambda: None

        expected = ScopeGrantExpectation(
            head=park.head, park=park.token(), lock_park=_held
        )
        queue = dev_queue_file().read_bytes()

        with pytest.raises(ScopeGrantNotAppliedError):
            approve_scope_drift_ticket(
                ACME_TICKET,
                ACME,
                [RECOVERY_FENCE],
                repo=RECOVERY_SLUG,
                expected=expected,
            )

        assert dev_queue_file().read_bytes() == queue


class TestRetryEligibility:
    @pytest.fixture
    def bound_park(self, make_park: Callable[..., RecoveryPark]) -> RecoveryPark:
        park = make_park()
        park.bind()
        return park

    def test_bound_signed_park_opens_retry(self, bound_park: RecoveryPark) -> None:
        snapshot = bound_park.snapshot()

        assert snapshot.refusal(_RETRY) is None
        assert snapshot.bound is not None
        assert snapshot.bound.entry.pr == PrRef(number=RECOVERY_BLOCKER_NUMBER)

    def test_touching_the_plan_without_editing_it_keeps_retry(
        self, bound_park: RecoveryPark
    ) -> None:
        plan = bound_park.worktree / ".cw" / "plan.md"
        plan.write_text(RECOVERY_PLAN, encoding="utf-8")

        assert bound_park.snapshot().refusal(_RETRY) is None

    @pytest.mark.parametrize(
        ("signature", "reason"),
        [
            ({"mechanism": "recipe"}, "human_signature_unproven"),
            ({"actor": ""}, "human_signature_unproven"),
            ({"plan_fingerprint": "0" * 64}, "plan_changed"),
            ({"files": ["src/other.py"]}, "plan_changed"),
            ({"worktree": "/elsewhere"}, "worktree_mismatch"),
            ({"scope_policy": None}, "scope_gate_unavailable"),
            ({"scope_policy": "0" * 64}, "policy_changed"),
            ({"review_policy": "0" * 64}, "policy_changed"),
        ],
    )
    def test_the_signature_must_still_describe_the_row(
        self,
        bound_park: RecoveryPark,
        signature: dict[str, object],
        reason: str,
    ) -> None:
        current = bound_park.row().plan_signature
        assert current is not None
        bound_park.edit_row(plan_signature=current.model_copy(update=signature))

        assert bound_park.snapshot().refusal(_RETRY) == reason
        assert bound_park.snapshot().refusal(_REPLAN) is None

    def test_a_recipe_signature_counts_where_no_human_was_required(
        self, bound_park: RecoveryPark
    ) -> None:
        current = bound_park.row().plan_signature
        assert current is not None
        recipe = {"mechanism": "recipe", "actor": "", "human_required": False}
        bound_park.edit_row(plan_signature=current.model_copy(update=recipe))

        assert bound_park.snapshot().refusal(_RETRY) is None

    @pytest.mark.parametrize(
        ("row", "reason"),
        [
            ({"plan_signature": None}, "plan_unsigned"),
            ({"plan_approved_at": None}, "plan_unsigned"),
            ({"plan_approved_fingerprint": None}, "plan_changed"),
            ({"scope_drift_approved_extra_files": ["x.py"]}, "prior_grant"),
            ({"blocked_on_pr": PrRef(number=3)}, "external_blocker_open"),
        ],
    )
    def test_row_authority_that_blocks_retry(
        self, bound_park: RecoveryPark, row: dict[str, object], reason: str
    ) -> None:
        bound_park.edit_row(**row)

        assert bound_park.snapshot().refusal(_RETRY) == reason

    def test_an_edited_or_missing_plan(self, bound_park: RecoveryPark) -> None:
        plan = bound_park.worktree / ".cw" / "plan.md"
        plan.write_text(RECOVERY_PLAN + "- src/more.py\n", encoding="utf-8")
        assert bound_park.snapshot().refusal(_RETRY) == "plan_changed"

        plan.unlink()

        assert bound_park.snapshot().refusal(_RETRY) == "plan_unreadable"

    def test_a_moved_worktree_configuration(
        self, bound_park: RecoveryPark, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec(ACME, bound_park.repo, worktree_base=tmp_path / "moved")
        )

        assert bound_park.snapshot().refusal(_RETRY) == "worktree_mismatch"

    @pytest.mark.parametrize(
        ("extra", "reason"),
        [
            (executor_backend_extra("impl", "opencode"), "backend_unsupported"),
            (executor_backend_extra("impl", "local"), "backend_unsupported"),
            ({"pipeline": {"stages": ["plan", "review"]}}, "stage_unavailable"),
        ],
        ids=["opencode", "local", "no-impl-stage"],
    )
    def test_the_impl_lane_must_check_the_retry_boundary(
        self,
        bound_park: RecoveryPark,
        tmp_path: Path,
        extra: dict[str, object],
        reason: str,
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                ACME,
                bound_park.repo,
                worktree_base=tmp_path / "dispatched",
                extra=extra,
            )
        )

        assert bound_park.snapshot().refusal(_RETRY) == reason

    def test_a_removed_scope_gate(self, bound_park: RecoveryPark) -> None:
        (Path.home() / ".claude/scripts/check_plan_scope_conformance.py").unlink()

        assert bound_park.snapshot().refusal(_RETRY) == "scope_gate_unavailable"

    def test_changed_thresholds(self, bound_park: RecoveryPark) -> None:
        (bound_park.worktree / "pyproject.toml").write_text(
            "[tool.cw.scope_conformance]\nabs_floor = 90\n", encoding="utf-8"
        )

        assert bound_park.snapshot().refusal(_RETRY) == "policy_changed"

    @pytest.mark.parametrize(
        ("paths", "plan", "refused"),
        [
            ([RECOVERY_FENCE], "signed", False),
            (["src/outside.py"], "signed", True),
            (["src/outside.py"], "older", False),
        ],
        ids=["inside-fence", "outside-fence", "other-plan"],
    )
    def test_only_a_carried_grant_widens_the_fence(
        self,
        bound_park: RecoveryPark,
        paths: list[str],
        plan: str,
        refused: bool,
    ) -> None:
        row = bound_park.row()
        fingerprint = row.plan_approved_fingerprint if plan == "signed" else "0" * 64
        grant = make_grant(
            client=ACME,
            ticket_id=ACME_TICKET,
            row_created_at=row.created_at,
            plan_fingerprint=fingerprint,
            paths=paths,
        )
        bound_park.edit_row(scope_grants=[grant])

        expected = "prior_grant" if refused else None
        assert bound_park.snapshot().refusal(_RETRY) == expected

    def test_a_second_prerequisite_is_an_open_blocker(
        self, bound_park: RecoveryPark
    ) -> None:
        entries = [*bound_park.row().merge_prerequisites, prerequisite_entry(12)]
        bound_park.edit_row(merge_prerequisites=entries)

        assert bound_park.snapshot().refusal(_RETRY) == "external_blocker_open"

    def test_two_bound_blockers_are_not_sole(self, bound_park: RecoveryPark) -> None:
        [entry] = bound_park.row().merge_prerequisites
        twin = entry.model_copy(update={"pr": PrRef(number=12)})
        bound_park.edit_row(merge_prerequisites=[entry, twin])

        assert bound_park.snapshot().refusal(_RETRY) == "blocker_not_sole"

    def test_a_binding_for_another_park_does_not_count(
        self, bound_park: RecoveryPark
    ) -> None:
        bound_park.edit_row(completed_at=PARK_PARKED_AT + timedelta(minutes=1))
        # Unmerged, the stale binding's PR is just another open prerequisite.
        assert bound_park.snapshot().refusal(_RETRY) == "external_blocker_open"
        [entry] = bound_park.row().merge_prerequisites
        landed = entry.model_copy(update={"satisfied_at": PARK_PARKED_AT})
        bound_park.edit_row(merge_prerequisites=[landed])

        assert bound_park.snapshot().refusal(_RETRY) == "blocker_unrecorded"


class TestReplan:
    def test_returns_to_plan_holding_authority_on_the_receipt(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        names = _write_artifacts(park.worktree)
        row = park.row()
        grant = make_grant(client=ACME, ticket_id=ACME_TICKET)
        feedback = _feedback(park.head)
        park.edit_row(
            scope_grants=[grant],
            review_feedback=feedback,
            attempts=3,
            unproductive_attempts=2,
            regress_attempts=1,
            hold_finalize="manual",
            signoff="operator",
            scope_hint="large",
            scope_drift_approved_extra_files=["x.py"],
            scope_drift_approved_head=park.head,
        )
        request = park.request(_REPLAN)

        result = recover(park, request=request)

        assert (result.outcome, result.changed, result.event_recorded) == (
            "applied",
            True,
            True,
        )
        assert result.archive is None
        assert result.held_prerequisite is None
        assert result.current == (QueueItemStatus.PENDING, Stage.PLAN, None)
        after = park.row()
        assert after.stage == Stage.PLAN
        assert after.status == QueueItemStatus.PENDING
        assert after.session_id is None
        assert (after.attempts, after.unproductive_attempts) == (3, 2)
        assert after.regress_attempts == 1
        assert (after.hold_finalize, after.signoff, after.scope_hint) == (
            "manual",
            "operator",
            "large",
        )
        assert after.adopted_pr_url == RECOVERY_PR_URL
        assert after.adopted_head_sha == park.head
        assert after.branch == RECOVERY_BRANCH
        assert after.plan_approved_at is None
        assert after.plan_approved_fingerprint is None
        assert after.plan_signature is None
        assert after.review_feedback is None
        assert after.scope_grants == []
        assert after.scope_drift_approved_extra_files is None
        assert after.scope_drift_approved_head is None
        assert after.park_blocker_digest is None
        _assert_replan_receipt(park, row, request)
        replaced = after.scope_recoveries[0].replaced
        assert replaced is not None
        assert replaced.review_feedback == feedback
        assert replaced.scope_grants == [grant]
        _assert_replan_archive(park, request, names)

    def test_a_prerequisite_still_holding_the_row_is_named(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()

        result = recover(park)

        assert result.held_prerequisite == RECOVERY_BLOCKER_NUMBER
        assert len(park.row().merge_prerequisites) == 1

    def test_an_absent_worktree_has_nothing_to_archive(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        tmp_path: Path,
    ) -> None:
        park = make_park()
        park.worktree.rename(tmp_path / "gone")

        result = recover(park)

        assert result.outcome == "applied"
        assert result.receipt.archived == []
        assert result.receipt.state == "settled"

    @pytest.mark.parametrize("backend", ["claude-native", "codex"])
    def test_a_reviewing_plan_lane_applies(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        backend: str,
    ) -> None:
        park = make_park(client_extra=executor_backend_extra("plan", backend))

        assert recover(park).outcome == "applied"

    @pytest.mark.parametrize("backend", ["opencode", "local"])
    def test_an_unsupported_plan_lane_writes_nothing(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        backend: str,
    ) -> None:
        park = make_park(client_extra=executor_backend_extra("plan", backend))
        marked = (
            RECOVERY_PLAN + "\n<!-- plan-spec-reviewed: 2026-12-01 v2 -->\n"
            "<!-- plan-soundness-reviewed: 2026-12-01 v1 -->\n"
        )
        (park.worktree / ".cw" / "plan.md").write_text(marked, encoding="utf-8")

        reason = _unchanged(park, lambda: recover(park))

        assert reason == "backend_unsupported"

    def test_a_config_change_between_read_and_lock_refuses(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        tmp_path: Path,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        write_clients_yaml(
            ClientSpec(
                ACME,
                park.repo,
                worktree_base=tmp_path / "dispatched",
                extra=executor_backend_extra("plan", "opencode"),
            )
        )

        reason = _unchanged(park, lambda: recover(park, request=request))

        assert reason == "backend_unsupported"


class TestRequestRefusals:
    @pytest.mark.parametrize(
        ("request_fields", "reason"),
        [
            ({"expected_park": "recovery-" + "0" * 64}, "park_changed"),
            ({"expected_head": _OTHER_HEAD}, "stale_head"),
        ],
    )
    def test_stale_expectations(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        request_fields: dict[str, str],
        reason: str,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN, **request_fields)

        assert _unchanged(park, lambda: recover(park, request=request)) == reason

    @pytest.mark.parametrize(
        ("view", "reason"),
        [
            ({"headRefOid": _OTHER_HEAD}, "stale_head"),
            ({"state": "CLOSED"}, "park_changed"),
            ({"isCrossRepository": True}, "park_changed"),
            ({"baseRefName": "release"}, "base_moved"),
            ({"headRefOid": None}, "head_unavailable"),
        ],
    )
    def test_the_live_pr_is_rechecked(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        view: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park()
        park.script_adopted_pr(**view)

        assert _unchanged(park, lambda: recover(park)) == reason

    def test_unreadable_gh_and_unresolved_repo(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        assert _unchanged(park, lambda: recover(park, repo=None)) == "park_changed"
        park.gh.reply("pr", "view", RECOVERY_PR_URL, returncode=1)

        assert _unchanged(park, lambda: recover(park)) == "head_unavailable"

    @pytest.mark.parametrize("action", [_REPLAN, _RETRY])
    def test_a_worktree_on_another_branch(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        action: ScopeRecoveryAction,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        subprocess_branch = "topic/elsewhere"
        git_in(park.worktree, "checkout", "-q", "-b", subprocess_branch)

        reason = _unchanged(park, lambda: recover(park, action))

        assert reason == "worktree_mismatch"

    def test_a_detached_or_unreadable_worktree(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        git_in(park.worktree, "checkout", "-q", "--detach")
        assert _unchanged(park, lambda: recover(park)) == "worktree_mismatch"

        def _timeout(argv: list[str], **_kw: object) -> None:
            raise subprocess.TimeoutExpired(argv, 10)

        monkeypatch.setattr("cw.merge_probe.run_git", _timeout)

        assert _unchanged(park, lambda: recover(park)) == "head_unavailable"

    def test_a_row_no_longer_parked(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        park.edit_row(status=QueueItemStatus.PENDING)

        reason = _unchanged(park, lambda: recover(park, request=request))

        assert reason == "park_changed"

    def test_a_same_head_replacement_park_outdates_the_token(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        _route_drift_park(park, drift_details(park.extras))
        # The dispatch tick settles the pin after the session ends.
        park.edit_row(adopted_repin_due=False)

        reason = _unchanged(park, lambda: recover(park, request=request))

        assert reason == "park_changed"
        assert park.snapshot().refusal(_REPLAN) is None
        assert park.row().adopted_head_sha == park.head

    def test_a_guarded_or_plain_grant_that_wins_the_park(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        park.gh.reply(
            "api",
            f"repos/{{owner}}/{{repo}}/git/refs/heads/{RECOVERY_BRANCH}",
            stdout=f"{park.head}\n",
        )
        approve_scope_drift_ticket(
            ACME_TICKET, ACME, [RECOVERY_UPSTREAM[0]], repo=RECOVERY_SLUG
        )
        queue = dev_queue_file().read_bytes()

        error = _refused(lambda: recover(park, request=request))

        assert error.reason == "park_changed"
        assert dev_queue_file().read_bytes() == queue

    def test_a_grant_after_a_replan_finds_no_park(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        recover(park)
        queue = dev_queue_file().read_bytes()

        with pytest.raises(ApproveGateError, match="expected BLOCKED_ON_USER"):
            approve_scope_drift_ticket(
                ACME_TICKET, ACME, [RECOVERY_UPSTREAM[0]], repo=RECOVERY_SLUG
            )

        assert dev_queue_file().read_bytes() == queue
        assert park.row().scope_grants == []

    def test_missing_row(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        save_dev_queue(load_dev_queue().model_copy(update={"tasks": []}))

        reason = _refused(lambda: recover(park, request=request)).reason

        assert reason == "park_changed"

    def test_a_live_session_is_never_stopped(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        park.edit_session(status=SessionStatus.ACTIVE, surface_ref="abcd1234")
        mock_native_daemon._live.add("abcd1234")
        request = park.request(_REPLAN)

        with pytest.raises(ScopeRecoveryNotAppliedError) as caught:
            recover(park, request=request)

        assert caught.value.reason == "live_session"
        assert caught.value.session_ids == (RECOVERY_SESSION,)
        assert load_state().sessions[0].status == SessionStatus.ACTIVE

    def test_an_unreadable_roster(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        mock_native_daemon.roster_unreadable = True

        assert _unchanged(park, lambda: recover(park)) == "roster_unreadable"

    def test_an_active_gate(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.edit_row(disposition="finalize_gate_held")

        assert _unchanged(park, lambda: recover(park)) == "human_gate"


class TestRetry:
    def test_requeues_impl_on_the_unchanged_signed_plan(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        tip = park.merge_blocker()
        grant = make_grant(client=ACME, ticket_id=ACME_TICKET, paths=[RECOVERY_FENCE])
        park.edit_row(
            attempts=3,
            regress_attempts=1,
            scope_grants=[grant],
            review_feedback=_feedback(_OTHER_HEAD),
            regressed_into_stage=Stage.IMPL,
            hold_finalize="manual",
        )
        before = park.row()
        request = park.request(_RETRY)

        result = recover(park, request=request)

        assert (result.outcome, result.changed, result.event_recorded) == (
            "applied",
            True,
            True,
        )
        assert result.current == (QueueItemStatus.PENDING, Stage.IMPL, None)
        assert result.held_prerequisite is None
        after = park.row()
        assert after.session_id is None
        assert after.completed_at is None
        assert after.regressed_into_stage is None
        assert after.review_feedback is None
        assert (after.attempts, after.regress_attempts) == (3, 1)
        assert after.hold_finalize == "manual"
        assert after.scope_grants == [grant]
        assert after.plan_signature == before.plan_signature
        assert after.plan_approved_at == before.plan_approved_at
        assert after.plan_hold is None
        [entry] = after.merge_prerequisites
        [receipt] = after.scope_recoveries
        assert entry.satisfied_at == receipt.applied_at
        assert open_retry(after) == receipt
        assert receipt.state == "pending"
        assert receipt.replaced is None
        assert receipt.archived is None
        assert receipt.proof is not None
        assert receipt.proof.proof_base_oid == tip
        assert (park.worktree / ".cw" / "plan.md").is_file()
        [event] = events_of(OrchestratorEventType.TICKET_REQUEUED)
        assert event.payload["to_stage"] == "impl"
        assert event.payload["regressed"] is False
        assert event.payload["granted_files"] == []
        assert "archive_state" not in event.payload
        assert {
            key: event.payload[key]
            for key in (
                "base_branch",
                "bound_base_oid",
                "proof_base_oid",
                "blocker_repo",
                "blocker_pr",
                "merge_commit",
            )
        } == {
            "base_branch": "main",
            "bound_base_oid": park.base,
            "proof_base_oid": tip,
            "blocker_repo": RECOVERY_SLUG,
            "blocker_pr": RECOVERY_BLOCKER_NUMBER,
            "merge_commit": tip,
        }

    def test_feedback_on_the_pinned_head_survives_and_a_stamp_is_kept(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        feedback = _feedback(park.head)
        [entry] = park.row().merge_prerequisites
        stamped = entry.model_copy(update={"satisfied_at": PARK_PARKED_AT})
        park.edit_row(review_feedback=feedback, merge_prerequisites=[stamped])

        recover(park, _RETRY)

        assert park.row().review_feedback == feedback
        assert park.row().merge_prerequisites[0].satisfied_at == PARK_PARKED_AT

    def test_squash_refuses_and_leaves_replan_open(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker(squash=True)
        head = git_in(park.repo, "rev-parse", f"origin/{RECOVERY_BRANCH}")
        request = park.request(_RETRY)

        error = _refused(lambda: recover(park, request=request))

        assert (error.reason, error.replan_available) == ("scope_still_exceeded", True)
        assert recover(park).outcome == "applied"
        assert git_in(park.repo, "rev-parse", f"origin/{RECOVERY_BRANCH}") == head

    def test_an_action_refusal_names_whether_replan_is_open(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()

        error = _refused(lambda: recover(park, _RETRY))

        assert (error.reason, error.replan_available) == ("blocker_unrecorded", True)

    def test_a_head_moved_in_the_worktree(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        git_in(park.worktree, "commit", "-q", "--allow-empty", "-m", "local")

        assert _unchanged(park, lambda: recover(park, _RETRY)) == "stale_head"

    @pytest.mark.parametrize(
        ("second", "reason"),
        [("0" * 40, "base_moved"), (None, "blocker_unverified")],
    )
    def test_the_origin_base_is_reread_under_the_lock(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
        second: str | None,
        reason: str,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        monkeypatch.setattr(
            "cw.dev_queue.scope_recovery.branch_head_sha_on_origin",
            lambda *_a, **_kw: (second, True),
        )

        assert _unchanged(park, lambda: recover(park, _RETRY)) == reason

    def test_a_park_that_became_eligible_after_the_proof_read(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        request = park.request(_RETRY)
        seen: list[str] = []

        def _flaky(task: TicketTask) -> RecoveryFacts:
            facts = read_recovery_facts(task)
            seen.append(task.ticket_id)
            return facts if len(seen) > 1 else facts._replace(impl_backend="local")

        reason = _unchanged(
            park, lambda: recover(park, request=request, read_facts=_flaky)
        )

        assert reason == "park_changed"

    def test_unresolved_repo_reads_no_proof(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()

        reason = _unchanged(park, lambda: recover(park, _RETRY, repo=None))

        assert reason == "park_changed"

    def test_an_unknown_client_fetches_nothing(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_RETRY)
        write_clients_yaml(ClientSpec("someone-else", park.repo))

        reason = _unchanged(park, lambda: recover(park, request=request))

        assert reason == "park_changed"


class TestReplacedPrerequisite:
    def test_a_bound_pr_closed_unmerged_stays_removable(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        park.bind()
        recover(park)
        client = get_client(ACME)

        assert claim_next(client, lane=DEFAULT_LANE) is None
        held = park.row()
        assert held.disposition == "dependency_hold"
        assert held.blocked_on_pr == PrRef(number=RECOVERY_BLOCKER_NUMBER)
        removed = remove_prerequisite(
            ACME_TICKET, ACME, PrRef(number=RECOVERY_BLOCKER_NUMBER)
        )

        assert removed.released is True
        claimed = claim_next(client, lane=DEFAULT_LANE)
        assert claimed is not None
        assert claimed.stage == Stage.PLAN
        row = park.row()
        assert row.merge_prerequisites == []
        assert row.plan_hold is not None
        assert row.plan_hold.signed_at is None


class TestReplay:
    @pytest.mark.parametrize("action", [_REPLAN, _RETRY])
    def test_the_effective_transition_replays_without_a_write(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        mock_native_daemon: FakeNativeDaemonClient,
        action: ScopeRecoveryAction,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        request = park.request(action)
        first = recover(park, request=request)
        queue = dev_queue_file().read_bytes()
        calls = len(park.gh.calls)
        # A replay reads no daemon, gh or config.
        mock_native_daemon.roster_unreadable = True

        again = recover(park, request=request, repo=None, bounded=True)

        assert (again.outcome, again.changed, again.event_recorded) == (
            "already_applied",
            False,
            True,
        )
        assert again.receipt == first.receipt
        assert again.current == first.current
        assert dev_queue_file().read_bytes() == queue
        assert len(park.gh.calls) == calls
        assert len(events_of(OrchestratorEventType.TICKET_REQUEUED)) == 1
        lookup = lookup_replay(ACME_TICKET, ACME, request)
        assert lookup is not None
        assert (lookup.stale_reason, lookup.needs_write) == (None, False)

    def test_an_unapplied_token_has_no_replay(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()

        assert lookup_replay(ACME_TICKET, ACME, park.request(_REPLAN)) is None

    @pytest.mark.parametrize(
        ("mutate", "request_fields", "reason"),
        [
            (None, {"action": _RETRY}, "other_action"),
            (None, {"expected_head": _OTHER_HEAD}, "stale_head"),
            ("newer_row", {}, "owner_changed"),
            ("recreated", {}, "owner_changed"),
            ("cancel", {}, "row_cancelled"),
            ("invalidate", {}, "retry_invalidated"),
            ("supersede", {}, "park_replaced"),
            ("later", {}, "park_replaced"),
        ],
    )
    def test_history_is_stale_and_writes_nothing(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        mutate: str | None,
        request_fields: dict[str, str],
        reason: str,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        recover(park, request=request)
        _mutate_after_replan(park, mutate)
        queue = dev_queue_file().read_bytes()

        result = recover(park, request=request._replace(**request_fields))

        assert (result.outcome, result.changed) == ("stale", False)
        assert result.stale_reason == reason
        assert result.event_recorded is True
        assert dev_queue_file().read_bytes() == queue

    def test_a_new_drift_park_replaces_a_settled_replan(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        recover(park, request=request)
        _route_drift_park(park, "a second drift")

        result = recover(park, request=request)

        assert result.stale_reason == "park_replaced"
        assert result.receipt.state == "settled"
        assert result.current.blocked_reason == "plan_scope_drift"

    def test_a_settled_retry_replays_until_a_later_episode(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        request = park.request(_RETRY)
        recover(park, request=request)
        store = load_dev_queue()
        enter_stage(store.tasks[0], Stage.REVIEW)
        transition_task_status(store.tasks[0], QueueItemStatus.BLOCKED_ON_USER)
        save_dev_queue(store)
        assert recover(park, request=request).outcome == "already_applied"

        requeue_ticket(
            ACME_TICKET,
            ACME,
            "impl",
            allow_regress=True,
            native_daemon=mock_native_daemon,
        )
        regressed = recover(park, request=request)
        _route_drift_park(park, "again")
        parked = recover(park, request=request)

        for result in (regressed, parked):
            assert (result.outcome, result.stale_reason) == ("stale", "park_replaced")
            assert result.receipt.state == "settled"

    def test_competing_requests_apply_once(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        # Both pass the lockless replay check before either takes the lock.
        barrier = Barrier(2, timeout=60)
        monkeypatch.setattr(
            "cw.dev_queue.scope_recovery._refuse_if_live_session",
            lambda *_a, **_kw: barrier.wait(),
        )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _n: recover(park, request=request), range(2))
            )

        assert sorted(r.outcome for r in results) == ["already_applied", "applied"]
        assert len(park.row().scope_recoveries) == 1
        assert len(events_of(OrchestratorEventType.TICKET_REQUEUED)) == 1

    def test_a_refusal_beaten_by_a_winner_replays_it(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        real = "cw.dev_queue.scope_recovery._refuse_if_live_session"
        with monkeypatch.context() as patched:

            def _winner_then_live(*_a: object, **_kw: object) -> None:
                patched.setattr(real, lambda *_x, **_y: None)
                assert recover(park, request=request).outcome == "applied"
                msg = "live"
                raise RequeueLiveSessionError(msg, session_ids=("s",))

            patched.setattr(real, _winner_then_live)

            result = recover(park, request=request)

        assert result.outcome == "already_applied"

    def test_a_receipt_gone_before_the_lock_is_refused(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        monkeypatch.setattr(
            "cw.dev_queue.scope_recovery.record_event",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("inbox")),
        )
        recover(park, request=request)
        stores = iter([load_dev_queue()])
        real = load_dev_queue

        def _then_empty() -> object:
            return next(stores, real().model_copy(update={"tasks": []}))

        monkeypatch.setattr("cw.dev_queue.scope_recovery.load_dev_queue", _then_empty)

        reason = _refused(lambda: recover(park, request=request)).reason

        assert reason == "park_changed"


def _mutate_after_replan(park: RecoveryPark, mutate: str | None) -> None:
    if mutate is None:
        return
    store = load_dev_queue()
    task = store.tasks[0]
    [receipt] = task.scope_recoveries
    if mutate == "newer_row":
        store.tasks.append(
            make_task(created_at=datetime(2027, 1, 1, tzinfo=UTC), branch="b")
        )
    elif mutate == "recreated":
        task.created_at = datetime(2027, 1, 1, tzinfo=UTC)
    elif mutate == "cancel":
        transition_task_status(task, QueueItemStatus.CANCELLED)
    elif mutate == "invalidate":
        receipt.state = "invalidated"
    elif mutate == "supersede":
        receipt.superseded_at = PARK_PARKED_AT
    else:
        task.scope_recoveries.append(make_receipt(client=ACME, ticket_id=ACME_TICKET))
    save_dev_queue(store)
    assert park.row() is not None


def _drift_sentinel(park: RecoveryPark, details: str) -> dict[str, object]:
    result = load_state().sessions[0].last_result
    assert result is not None
    sentinel: dict[str, object] = json.loads(json.dumps(result))
    blocker = sentinel["blocker"]
    assert isinstance(blocker, dict)
    blocker["details"] = details
    return sentinel


def _route_drift_park(park: RecoveryPark, details: str, **row: object) -> TicketTask:
    """Route a drift sentinel through dispatch for the row's IMPL claim."""
    sentinel = _drift_sentinel(park, details)
    store = load_dev_queue()
    task = store.tasks[0]
    task.stage = Stage.IMPL
    task.status = QueueItemStatus.RUNNING
    task.session_id = RECOVERY_SESSION
    for name, value in row.items():
        setattr(task, name, value)
    clients = {ACME: get_client(ACME)}
    assert apply_staged_decision(task, "blocked", sentinel, clients)
    save_dev_queue(store)
    return task


class TestDriftParkStamp:
    def test_an_adopted_drift_park_records_its_blocker_digest(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.edit_row(scope_recoveries=[make_receipt(client=ACME)])

        task = _route_drift_park(park, "new details")

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.park_blocker_digest == blocker_digest(
            "plan_scope_drift", "new details"
        )
        [receipt] = task.scope_recoveries
        assert receipt.superseded_at is not None
        assert (receipt.state, receipt.closed_reason) == ("invalidated", "superseded")

    def test_a_blocker_without_details_still_has_a_digest(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        sentinel = _drift_sentinel(park, "x")
        blocker = sentinel["blocker"]
        assert isinstance(blocker, dict)
        del blocker["details"]
        store = load_dev_queue()
        task = store.tasks[0]
        task.status = QueueItemStatus.RUNNING

        apply_staged_decision(task, "blocked", sentinel, {ACME: get_client(ACME)})

        assert task.park_blocker_digest == blocker_digest("plan_scope_drift", None)

    @pytest.mark.parametrize("row", [{"adopted_pr_url": None}, {"stage": Stage.REVIEW}])
    def test_other_parks_are_not_stamped(
        self, make_park: Callable[..., RecoveryPark], row: dict[str, object]
    ) -> None:
        park = make_park()
        park.edit_row(scope_recoveries=[make_receipt(client=ACME)])

        task = _route_drift_park(park, "new details", **row)

        assert task.park_blocker_digest is None
        assert task.scope_recoveries[0].superseded_at is None


class TestRestart:
    @pytest.mark.parametrize("action", [_REPLAN, _RETRY])
    def test_a_failed_first_save_leaves_park_and_files(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
        action: ScopeRecoveryAction,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        request = park.request(action)

        def _full(_store: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        with monkeypatch.context() as patched:
            patched.setattr("cw.dev_queue.scope_recovery.save_dev_queue", _full)
            queue = dev_queue_file().read_bytes()
            tree = _cw_tree(park.worktree)
            with pytest.raises(OSError, match="disk full"):
                recover(park, request=request)

        assert dev_queue_file().read_bytes() == queue
        assert _cw_tree(park.worktree) == tree
        assert recover(park, request=request).outcome == "applied"

    @pytest.mark.parametrize("survived", range(len(ARCHIVE_NAMES)))
    def test_death_at_each_rename_is_finished_by_replay(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
        survived: int,
    ) -> None:
        park = make_park()
        names = _write_artifacts(park.worktree)
        park.edit_row(review_feedback=_feedback(park.head))
        request = park.request(_REPLAN)
        real = Path.rename
        done: list[Path] = []

        def _dying(self: Path, target: Path) -> Path:
            if len(done) == survived:
                raise KeyboardInterrupt
            done.append(self)
            return real(self, target)

        with monkeypatch.context() as patched:
            patched.setattr(Path, "rename", _dying)
            with pytest.raises(KeyboardInterrupt):
                recover(park, request=request)
        crashed = park.row()
        assert crashed.review_feedback is None
        assert crashed.scope_recoveries[0].state == "pending"
        replaced = crashed.scope_recoveries[0].replaced
        assert replaced is not None
        assert replaced.review_feedback == _feedback(park.head)

        result = recover(park, request=request)

        assert (result.outcome, result.changed) == ("already_applied", True)
        assert result.receipt.state == "settled"
        assert result.archive is None
        assert sorted(p.name for p in _archive_dir(park).iterdir()) == sorted(names)
        assert len(events_of(OrchestratorEventType.TICKET_REQUEUED)) == 1

    def test_a_failed_save_after_the_renames(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        saves: list[object] = []

        def _second_fails(store: object) -> None:
            if saves:
                msg = "disk full"
                raise OSError(msg)
            saves.append(store)
            save_dev_queue(store)

        with monkeypatch.context() as patched:
            patched.setattr("cw.dev_queue.scope_recovery.save_dev_queue", _second_fails)
            with pytest.raises(OSError, match="disk full"):
                recover(park, request=request)
        assert park.row().scope_recoveries[0].state == "pending"

        result = recover(park, request=request)

        assert (result.changed, result.receipt.state) == (True, "settled")

    def test_an_archive_conflict_stays_pending_until_replay(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)

        def _locked(self: Path, _target: Path) -> Path:
            msg = f"permission denied: {self.name}"
            raise PermissionError(msg)

        with monkeypatch.context() as patched:
            patched.setattr(Path, "rename", _locked)
            result = recover(park, request=request)
            assert result.archive is not None
            assert result.archive.names == ("plan.md",)
            assert "permission denied" in result.archive.cause
            assert (result.outcome, result.receipt.state) == ("applied", "pending")
            [event] = events_of(OrchestratorEventType.TICKET_REQUEUED)
            assert event.payload["archive_state"] == "pending"
            still = recover(park, request=request)
            assert (still.changed, still.archive) == (False, result.archive)
        # The claim parked the row; finishing the archive releases it.
        store = load_dev_queue()
        transition_task_status(
            store.tasks[0],
            QueueItemStatus.BLOCKED_ON_USER,
            disposition="scope_archive_incomplete",
        )
        save_dev_queue(store)

        done = recover(park, request=request)

        assert (done.outcome, done.changed) == ("already_applied", True)
        assert done.current == (QueueItemStatus.PENDING, Stage.PLAN, None)
        row = park.row()
        assert row.disposition is None
        assert row.plan_hold is not None
        assert row.plan_hold.signed_at is None
        assert len(events_of(OrchestratorEventType.TICKET_REQUEUED)) == 1

    def test_a_failed_event_is_recorded_once_on_replay(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)

        def _down(*_a: object, **_kw: object) -> None:
            msg = "inbox unwritable"
            raise OSError(msg)

        with monkeypatch.context() as patched:
            patched.setattr("cw.dev_queue.scope_recovery.record_event", _down)
            result = recover(park, request=request)
            assert (result.outcome, result.event_recorded) == ("applied", False)
        assert "scope recovery event not recorded" in caplog.text
        assert park.row().scope_recoveries[0].event_recorded_at is None

        again = recover(park, request=request)

        assert (again.changed, again.event_recorded) == (False, True)
        assert len(events_of(OrchestratorEventType.TICKET_REQUEUED)) == 1

    def test_a_crash_after_the_event_does_not_repeat_it(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
    ) -> None:
        park = make_park()
        request = park.request(_REPLAN)
        recover(park, request=request)
        store = load_dev_queue()
        store.tasks[0].scope_recoveries[0].event_recorded_at = None
        save_dev_queue(store)

        again = recover(park, request=request)

        assert again.event_recorded is True
        [event] = events_of(OrchestratorEventType.TICKET_REQUEUED)
        assert park.row().scope_recoveries[0].event_recorded_at == event.created_at


class TestArchive:
    def _receipt(self, worktree: Path) -> object:
        return make_receipt(
            action=_REPLAN,
            proof=None,
            worktree=str(worktree),
            archived=archive_manifest(worktree),
        )

    @pytest.fixture
    def tree(self, tmp_path: Path) -> Path:
        cw_dir = tmp_path / "tree" / ".cw"
        cw_dir.mkdir(parents=True)
        (cw_dir / "plan.md").write_text("plan", encoding="utf-8")
        (cw_dir / "review-findings").mkdir()
        return tmp_path / "tree"

    def _target(self, tree: Path) -> Path:
        return tree / ".cw" / "archive" / f"scope-replan-{'2' * 32}"

    def test_manifest_hashes_only_the_plan_files(self, tree: Path) -> None:
        manifest = archive_manifest(tree)

        assert [(e.name, e.sha256 is not None) for e in manifest] == [
            ("plan.md", True),
            ("review-findings", False),
        ]

    def test_moving_is_idempotent(self, tree: Path) -> None:
        receipt = self._receipt(tree)
        task = make_task()

        assert finish_scope_archive(task, receipt).complete
        assert finish_scope_archive(task, receipt).complete
        assert receipt.state == "settled"
        assert task.status == QueueItemStatus.PENDING

    @pytest.mark.parametrize(
        ("damage", "cause"),
        [
            ("both", "both the file and its archived copy exist"),
            ("differs", "the archived copy differs from the recorded hash"),
            ("linked", "the archive path is a symbolic link"),
        ],
    )
    def test_conflicts_stay_pending(
        self, tree: Path, tmp_path: Path, damage: str, cause: str
    ) -> None:
        receipt = self._receipt(tree)
        target = self._target(tree)
        if damage == "linked":
            (tree / ".cw" / "archive").symlink_to(tmp_path)
        else:
            target.mkdir(parents=True)
            (target / "plan.md").write_text("tampered", encoding="utf-8")
            if damage == "differs":
                (tree / ".cw" / "plan.md").unlink()
        task = make_task(
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition="scope_archive_incomplete",
        )

        outcome = finish_scope_archive(task, receipt)

        assert not outcome.complete
        assert "plan.md" in outcome.names
        assert outcome.cause == cause
        assert receipt.state == "pending"
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_an_entry_gone_from_both_places_is_done(self, tree: Path) -> None:
        receipt = self._receipt(tree)
        (tree / ".cw" / "plan.md").unlink()

        assert finish_scope_archive(make_task(), receipt).complete

    def test_file_digest_ignores_links_and_unreadable_files(
        self, tree: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        link = tree / "link"
        link.symlink_to(tree / ".cw" / "plan.md")
        assert file_digest(link) is None
        assert file_digest(tree) is None

        def _denied(_self: Path) -> bytes:
            raise PermissionError

        monkeypatch.setattr(Path, "read_bytes", _denied)

        assert file_digest(tree / ".cw" / "plan.md") is None


class TestParkSession:
    def test_hot_archived_and_missing(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        make_park()
        hot = load_park_session(RECOVERY_SESSION)
        assert hot.session is not None
        assert hot.archived is False
        store = load_dev_queue()
        save_dev_queue(store.model_copy(update={"tasks": []}))
        prune_sessions(before=datetime(2030, 1, 1, tzinfo=UTC))

        archived = load_park_session(RECOVERY_SESSION)

        assert archived.session is not None
        assert archived.archived is True
        assert load_park_session("sess-").session is None
        assert load_park_session("nope").session is None
        assert load_park_session(None).session is None
        assert load_park_session("").session is None

    def test_an_unreadable_store_gives_no_record(
        self, make_park: Callable[..., RecoveryPark], caplog: pytest.LogCaptureFixture
    ) -> None:
        make_park()
        state_file().write_text("{not json", encoding="utf-8")

        assert load_park_session(RECOVERY_SESSION).session is None
        assert "unreadable" in caplog.text

    def test_a_restored_park_borrows_the_receipt_episode(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        row = park.row()
        restored_at = PARK_PARKED_AT + timedelta(hours=2)
        receipt = make_receipt(
            client=ACME,
            ticket_id=ACME_TICKET,
            row_created_at=row.created_at,
            state="invalidated",
            session_id=RECOVERY_SESSION,
            restored_parked_at=restored_at,
        )
        park.edit_row(
            session_id=None, completed_at=restored_at, scope_recoveries=[receipt]
        )
        restored = park.row()

        episode = park_episode(restored)

        assert episode == (RECOVERY_SESSION, restored_at, PARK_PARKED_AT)
        session = load_park_session(RECOVERY_SESSION).session
        assert park_worktree(restored, session) == park.worktree
        snapshot = park.snapshot()
        assert snapshot.base_refusal is None
        assert snapshot.refusal(_RETRY) == "blocker_unrecorded"

    def test_ownership_needs_a_record_and_a_matching_blocker(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        row = park.row()
        session = load_park_session(RECOVERY_SESSION).session
        digest = session_blocker_digest(ACME_TICKET, session)
        assert digest == row.park_blocker_digest
        assert digest is not None
        owns = {"parked_at": PARK_PARKED_AT, "digest": digest}

        assert episode_owner_matches(row, [row], session, **owns)
        assert not episode_owner_matches(row, [row], None, **owns)
        assert session_blocker_digest("ACM-2", session) is None
        assert session is not None
        result = session.last_result
        assert result is not None
        for broken in ({**result, "status": "shipped"}, {**result, "blocker": None}):
            session.last_result = broken
            assert session_blocker_digest(ACME_TICKET, session) is None


class TestBindBlocker:
    def test_adds_an_entry_bound_to_the_park(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        row = park.row()

        result = park.bind()

        assert (result.outcome, result.pr_number) == ("bound", 8)
        after = park.row()
        assert after.status == QueueItemStatus.BLOCKED_ON_USER
        [entry] = after.merge_prerequisites
        assert (entry.repo, entry.actor) == (RECOVERY_SLUG, "octo")
        [binding] = entry.scope_blockers
        signature = row.plan_signature
        assert signature is not None
        assert binding.session_id == RECOVERY_SESSION
        assert binding.parked_at == row.completed_at
        assert binding.blocker_digest == row.park_blocker_digest
        assert binding.head_sha == park.head
        assert (binding.base_branch, binding.bound_base_oid) == ("main", park.base)
        assert binding.plan_fingerprint == signature.plan_fingerprint
        assert binding.fence == [RECOVERY_FENCE]
        assert binding.park_extra_files == park.extras
        assert events_of(OrchestratorEventType.TICKET_REQUEUED) == []

    def test_annotates_an_existing_prerequisite(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.edit_row(merge_prerequisites=[prerequisite_entry(8, repo=RECOVERY_SLUG)])

        assert park.bind().outcome == "bound"

        [entry] = park.row().merge_prerequisites
        assert entry.actor == "operator"
        assert len(entry.scope_blockers) == 1

    def test_the_same_episode_is_unchanged(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        stale = park.token()
        park.bind()
        queue = dev_queue_file().read_bytes()

        result = record_scope_blocker(
            ACME_TICKET,
            ACME,
            PrRef(number=8),
            park=stale,
            read_facts=read_recovery_facts,
            repo=RECOVERY_SLUG,
            bound_base_oid=_OTHER_HEAD,
            actor="other",
        )

        assert result.outcome == "unchanged"
        assert dev_queue_file().read_bytes() == queue

    def test_a_new_episode_takes_a_new_binding(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.edit_row(completed_at=PARK_PARKED_AT + timedelta(minutes=1))

        assert park.bind().outcome == "bound"

        [entry] = park.row().merge_prerequisites
        assert len(entry.scope_blockers) == 2
        assert park.snapshot().refusal(_RETRY) is None

    @pytest.mark.parametrize(
        ("row", "reason"),
        [
            ({"disposition": "finalize_gate_held"}, "human_gate"),
            ({"plan_signature": None}, "plan_unsigned"),
            ({"blocked_on_pr": PrRef(number=3)}, "external_blocker_open"),
            (
                {"merge_prerequisites": [prerequisite_entry(12)]},
                "external_blocker_open",
            ),
        ],
    )
    def test_refusals_write_nothing(
        self,
        make_park: Callable[..., RecoveryPark],
        row: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park()
        park.edit_row(**row)

        assert _unchanged(park, park.bind) == reason

    def test_a_satisfied_other_binding_is_not_sole(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        [entry] = park.row().merge_prerequisites
        landed = entry.model_copy(update={"satisfied_at": PARK_PARKED_AT})
        park.edit_row(merge_prerequisites=[landed])

        assert _unchanged(park, lambda: park.bind(number=12)) == "blocker_not_sole"

    def test_stale_token_and_missing_row(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        call = {
            "park": "recovery-" + "0" * 64,
            "read_facts": read_recovery_facts,
            "repo": RECOVERY_SLUG,
            "bound_base_oid": park.base,
            "actor": "octo",
        }

        def _bind(ticket: str) -> object:
            return record_scope_blocker(ticket, ACME, PrRef(number=8), **call)

        assert _unchanged(park, lambda: _bind(ACME_TICKET)) == "park_changed"
        assert _unchanged(park, lambda: _bind("ACM-404")) == "park_changed"

    @pytest.mark.parametrize(
        ("view", "reason"),
        [
            ({"baseRefName": "release"}, "base_moved"),
            ({"headRefOid": _OTHER_HEAD}, "stale_head"),
        ],
    )
    def test_the_live_head_is_checked(
        self,
        make_park: Callable[..., RecoveryPark],
        view: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park()
        park.script_adopted_pr(**view)

        assert _unchanged(park, park.bind) == reason

    def test_unreadable_paths_cannot_be_bound(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park(reported_extras=["src/a,b.py"])

        assert _unchanged(park, park.bind) == "park_paths_unreadable"

    def test_a_terminal_row_cannot_be_declared(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        store = load_dev_queue()
        task = store.tasks[0]
        task.merge_prerequisites = [prerequisite_entry(n) for n in range(10, 18)]
        for entry in task.merge_prerequisites:
            entry.satisfied_at = PARK_PARKED_AT
        save_dev_queue(store)

        with pytest.raises(CwError, match="already has 8 merge prerequisites"):
            park.bind()

    def test_an_ordinary_requeue_regress_closes_receipts(
        self,
        make_park: Callable[..., RecoveryPark],
        recover: Callable[..., RecoveryResult],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        request = park.request(_RETRY)
        recover(park, request=request)
        _route_drift_park(park, "again")
        requeue_ticket(
            ACME_TICKET,
            ACME,
            "plan",
            allow_regress=True,
            native_daemon=mock_native_daemon,
        )

        result = recover(park, request=request)

        assert result.stale_reason == "retry_invalidated"
        assert result.receipt.closed_reason == "superseded"
