"""Tests for cw.reconcile.gate_recipes (RFC 0009 P1+P2, GitHub #1065)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cw.config import save_state
from cw.dev_queue import (
    _approve_ticket_locked,
    _marker_version,
    load_dev_queue,
    save_dev_queue,
)
from cw.gh import _PLAN_MARKER
from cw.models import (
    ClientConfig,
    CwState,
    DevQueueStore,
    LaneConfig,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Session,
    Stage,
    StagePipelineConfig,
    TicketTask,
)
from cw.outbox_producer import SKIP_ENQUEUE_FAILED, EnqueueOutcome
from cw.reconcile.deferred import DeferredReconcileJobs, run_post_lock_jobs
from cw.reconcile.gate_plan_probes import PlanProbes
from cw.reconcile.gate_predicates import (
    _clean_review_snapshot,
    _predicate_holds,
    _review_tier_verified,
)
from cw.reconcile.gate_recipes import (
    RECIPE_AUTO_ADOPT_PLAN,
    RECIPE_AUTO_APPROVE_REVIEW,
    GateRecipeCandidate,
    _act_auto_adopt_plan,
    _act_auto_approve_review,
    _detect_auto_approve_review,
    _find_blocked_task,
    _stamp_gate_recipe_failure,
    gate_recipe_will_release,
    resolve_gate_recipe_enabled,
    run_gate_recipes,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._reconcile_helpers import (
    call_and_drain,
    detect_adopt_plan_prefetched,
    forbidden_plan_fetch,
    run_gate_recipes_prefetched,
)
from tests._shared.default_paths import default_path
from tests._shared.outbox_builders import ProducedEntry, entries_for
from tests._shared.review_builders import plan_body, stub_fetch_plan
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task
from tests._tool_fakes import FakeGhCli
from tests._worktree_helpers import patch_worktree

_NOW = datetime(2026, 7, 8, 12, 0, 0, tzinfo=UTC)


# Lanes enabling both gate recipes on both the 'default' and 'fastlane' lanes —
# given to each test client so run_gate_recipes resolves the recipes enabled
# under the 3-tier per-lane precedence (RFC 0009 P4).
_GATE_LANES: list[dict[str, object]] = [
    {
        "name": lane,
        "gate_recipes": {
            "auto_approve_clean_review": True,
            "auto_adopt_clean_plan": True,
        },
    }
    for lane in ("default", "fastlane")
]


def _clean_result(
    *,
    must_fix_initial: int = 0,
    deferred: int = 0,
    recommendation: str = "PROCEED",
    forbidden_touched: bool = False,
    status: str = "review_pending_approval",
    agents_run: int = 1,
) -> dict[str, Any]:
    """Build a last_result dict matching a clean-review sentinel snapshot."""
    return {
        "status": status,
        "review": {
            "must_fix_initial": must_fix_initial,
            "should_fix": 0,
            "fix_cycles_used": 0,
            "deferred": deferred,
            "agents_run": agents_run,
        },
        "health": {
            "recommendation": recommendation,
            "any_incomplete_risk": False,
        },
        # #2767: a measured Large diff, so the recipe can verify the tier.
        "scope": {
            "tier": "large",
            "files": 17,
            "lines_estimate": 10,
            "lines_actual": 1280,
            "forbidden_touched": forbidden_touched,
        },
    }


def _make_task(
    ticket_id: str = "GEN-1",
    client: str = "acme",
    status: QueueItemStatus = QueueItemStatus.BLOCKED_ON_USER,
    stage: Stage = Stage.REVIEW,
    session_id: str | None = "sess-1",
    **kwargs: Any,
) -> TicketTask:
    return _make_ticket_task(
        ticket_id=ticket_id,
        client=client,
        status=status,
        stage=stage,
        session_id=session_id,
        **kwargs,
    )


def _make_session(
    ticket_id: str = "GEN-1",
    client: str = "acme",
    session_id: str = "sess-1",
    last_result: dict[str, Any] | None = None,
) -> Session:
    return _make_daemon_session(
        id=session_id,
        name=f"{client}/auto-dev/{ticket_id}",
        client=client,
        surface_ref=None,
        worktree_path=None,
        started_at=datetime.now(UTC),
        last_result=last_result,
    )


def _config(**kwargs: Any) -> OrchestratorConfig:
    kwargs.setdefault("gate_recipes_enabled", True)
    return OrchestratorConfig(**kwargs)


def _seam1_clients() -> dict[str, ClientConfig]:
    """Seam-1 per-lane clients dict for the direct ``_detect_*`` call sites.

    Client ``acme`` declares BOTH the ``default`` and ``fastlane`` lanes, each
    enabling both gate recipes, so that a task on either lane resolves enabled
    under the 3-tier ``resolve_gate_recipe_enabled`` precedence (several detect
    tests run tasks on ``fastlane``).
    """
    both_on = {RECIPE_AUTO_APPROVE_REVIEW: True, RECIPE_AUTO_ADOPT_PLAN: True}
    return {
        "acme": ClientConfig(
            name="acme",
            workspace_path=default_path("ws"),
            default_branch="main",
            lanes=[
                LaneConfig(name="default", gate_recipes=dict(both_on)),
                LaneConfig(name="fastlane", gate_recipes=dict(both_on)),
            ],
        )
    }


_SEAM1_CLIENTS = _seam1_clients()


_APPROVE_SLUG = "auto-approve-clean-review"
_ADOPT_SLUG = "auto-adopt-clean-plan"


def _gate_entry(entry: ProducedEntry, *, slug: str, session_id: str = "sess-1") -> str:
    """Assert *entry* is one gate-recipe outbox entry and return its single part.

    The marker names the recipe slug and the session, then an 8-char digest of
    the body; the producer enqueues for the audit mirror, not as the operator.
    """
    assert entry.entry.producer == "gate-recipe"
    assert re.fullmatch(f"gate-{slug}-{session_id}-[0-9a-f]{{8}}", entry.entry.marker)
    assert entry.entry.operator_authored is False
    assert entry.entry.redacted is False
    assert len(entry.parts) == 1
    return entry.parts[0]


class TestDetect:
    def test_detects_clean_review_pending_row(self) -> None:
        task = _make_task(lane="fastlane")
        session = _make_session(last_result=_clean_result())
        state = CwState(sessions=[session])

        candidates = _detect_auto_approve_review(
            state, [task], clients=_SEAM1_CLIENTS, config=_config()
        )

        assert len(candidates) == 1
        cand = candidates[0]
        assert cand.ticket_id == "GEN-1"
        assert cand.client == "acme"
        assert cand.lane == "fastlane"
        assert cand.recipe == RECIPE_AUTO_APPROVE_REVIEW
        assert cand.session_id == "sess-1"
        assert cand.evidence == {
            "must_fix_initial": 0,
            "deferred": 0,
            "recommendation": "PROCEED",
            "forbidden_touched": False,
            "agents_run": 1,
        }

    def test_non_blocked_status_yields_none(self) -> None:
        task = _make_task(status=QueueItemStatus.PENDING)
        session = _make_session(last_result=_clean_result())
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_latched_failure_yields_none_even_when_predicate_holds(self) -> None:
        """A row with a non-None gate_recipe_failed_at is excluded from
        detection regardless of how clean the current predicate looks —
        the whole point of the latch is to suppress re-detection of a
        persisting failure until something about the episode changes."""
        task = _make_task(gate_recipe_failed_at=_NOW)
        session = _make_session(last_result=_clean_result())
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_detect_auto_approve_review_excludes_branch_staleness_park(self) -> None:
        """#1823: a branch-staleness park is never auto-approved.

        The recipe's five-field clean-review predicate is derived entirely from
        ``session.last_result``, which the staleness gate never mutates — so a
        staleness-parked row satisfies every existing condition and would be
        auto-approved unless it is excluded on ``task.disposition``.
        """
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION

        task = _make_task(disposition=BRANCH_STALENESS_GATE_DISPOSITION)
        session = _make_session(last_result=_clean_result())
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_detect_auto_approve_review_excludes_review_staleness_park(self) -> None:
        """#2123: a review-staleness park is never auto-approved.

        The load-bearing regression test for the incident. The recipe's
        five-field clean-review predicate reads only ``session.last_result``,
        which this gate never mutates — a stale-artifact row satisfies every
        one of those fields (that is precisely the hole: the numbers are clean
        because they describe a *different* tree) and would be auto-approved
        unless it is excluded on ``task.disposition``.
        """
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION

        task = _make_task(disposition=REVIEW_STALENESS_GATE_DISPOSITION)
        session = _make_session(last_result=_clean_result())
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_wrong_last_result_status_yields_none(self) -> None:
        task = _make_task()
        session = _make_session(
            last_result=_clean_result(status="plan_pending_approval")
        )
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_no_session_id_yields_none(self) -> None:
        task = _make_task(session_id=None)
        state = CwState(sessions=[])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_missing_session_yields_none(self) -> None:
        task = _make_task(session_id="ghost")
        state = CwState(sessions=[])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_null_last_result_yields_none(self) -> None:
        task = _make_task()
        session = _make_session(last_result=None)
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    @pytest.mark.parametrize("section", ["review", "health", "scope"])
    def test_malformed_last_result_section_yields_none(self, section: str) -> None:
        """A review/health/scope section that is not a dict is not fireable,
        independent of which of the three sections is malformed."""
        task = _make_task()
        bad = _clean_result()
        bad[section] = "not-a-dict"
        session = _make_session(last_result=bad)
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"recommendation": "EXIT_FOR_HUMAN_REVIEW"},
            {"forbidden_touched": True},
            {"agents_run": 0},
        ],
    )
    def test_predicate_boundary_each_field_blocks(self, kwargs: dict[str, Any]) -> None:
        task = _make_task()
        session = _make_session(last_result=_clean_result(**kwargs))
        state = CwState(sessions=[session])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    @pytest.mark.parametrize(
        "kwargs",
        [{"must_fix_initial": 3}, {"deferred": 2}],
    )
    def test_resolved_and_deferred_findings_do_not_block(
        self, kwargs: dict[str, Any]
    ) -> None:
        """Fixed MUST_FIX findings and deferred ones are not a reason to page.

        A Large review reaches ``review_pending_approval`` only after its fix
        loop resolved every MUST_FIX, so ``must_fix_initial`` counts findings
        that are already fixed. A deferred finding is out-of-scope work
        recorded for follow-up. Both stay in the snapshot as audit fields.
        """
        result = _clean_result(**kwargs)
        snapshot = _clean_review_snapshot(result)
        assert snapshot is not None
        assert _predicate_holds(snapshot) is True
        candidates = _detect_auto_approve_review(
            CwState(sessions=[_make_session(last_result=result)]),
            [_make_task()],
            clients=_SEAM1_CLIENTS,
            config=_config(),
        )
        assert len(candidates) == 1
        assert candidates[0].evidence[next(iter(kwargs))] == next(iter(kwargs.values()))

    @pytest.mark.parametrize(
        "row_kwargs",
        [{"scope_hint": "large"}, {"stage": Stage.PLAN}],
        ids=["operator_scope_hint_large", "earlier_stage_row"],
    )
    def test_ineligible_row_yields_none(self, row_kwargs: dict[str, Any]) -> None:
        """The operator's ``scope_hint: large`` and an off-stage row both page.

        ``scope_hint: large`` is the operator's own "gate this ticket". A row
        whose stage is not REVIEW is an earlier-stage report, and approving it
        would advance past stage work that never ran.
        """
        task = _make_task(**row_kwargs)
        session = _make_session(last_result=_clean_result())

        assert (
            _detect_auto_approve_review(
                CwState(sessions=[session]),
                [task],
                clients=_SEAM1_CLIENTS,
                config=_config(),
            )
            == []
        )

    def test_clean_review_with_zero_agents_run_does_not_satisfy_predicate(
        self,
    ) -> None:
        """Issue #1194: a 0/0/0 review that never actually ran a reviewer
        must not satisfy the clean-review predicate, even though the other
        four fields all look clean."""
        task = _make_task()
        result = _clean_result(agents_run=0)
        session = _make_session(last_result=result)
        state = CwState(sessions=[session])

        snapshot = _clean_review_snapshot(result)
        assert snapshot is not None
        assert _predicate_holds(snapshot) is False
        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_non_int_agents_run_fails_closed(self) -> None:
        """A malformed (non-int) agents_run fails the predicate rather than
        raising or accidentally passing via truthy coercion."""
        result = _clean_result()
        result["review"]["agents_run"] = "3"
        snapshot = _clean_review_snapshot(result)
        assert snapshot is not None
        assert _predicate_holds(snapshot) is False

    def test_bool_agents_run_fails_closed(self) -> None:
        """``bool`` is a subclass of ``int`` in Python, so a malformed
        ``agents_run: true`` payload must not slip past the isinstance
        guard via truthy coercion."""
        result = _clean_result()
        result["review"]["agents_run"] = True
        snapshot = _clean_review_snapshot(result)
        assert snapshot is not None
        assert _predicate_holds(snapshot) is False

    def test_1091_shaped_corrected_snapshot_predicate_holds(self) -> None:
        """#1104 regression: once Stage 1 correctly classifies a CI/CD content
        change as non-pipeline-logic (forbidden_touched=False), the existing
        auto-approve machinery already handles it correctly -- pinning the
        #1091-shaped corrected scope block (11 files, 33 lines) at the layer
        that actually enforces acceptance criterion 2."""
        task = _make_task(lane="fastlane")
        result = _clean_result(forbidden_touched=False)
        result["scope"]["files"] = 11
        result["scope"]["lines_actual"] = 33
        session = _make_session(last_result=result)
        state = CwState(sessions=[session])

        snapshot = _clean_review_snapshot(result)
        assert snapshot is not None
        assert _predicate_holds(snapshot) is True

        candidates = _detect_auto_approve_review(
            state, [task], clients=_SEAM1_CLIENTS, config=_config()
        )
        assert len(candidates) == 1

    def test_workflow_pipeline_logic_snapshot_still_blocks(self) -> None:
        """#1104 regression, acceptance criterion 3: a workflow diff that DOES
        touch pipeline-behavior YAML (e.g. a `run:` step body, contrasted with
        the inert-payload #1091 case above) must still set
        forbidden_touched=True and block auto-approve -- the content-vs-path
        distinction narrows false positives on inert payloads without
        weakening detection of genuine pipeline-logic edits."""
        task = _make_task(lane="fastlane")
        result = _clean_result(forbidden_touched=True)
        result["scope"]["files"] = 1
        result["scope"]["lines_actual"] = 2
        session = _make_session(last_result=result)
        state = CwState(sessions=[session])

        snapshot = _clean_review_snapshot(result)
        assert snapshot is not None
        assert _predicate_holds(snapshot) is False

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )


class TestGateRecipeWillRelease:
    """The park-time check dispatch Rule 1 uses to decide whether to page.

    It must agree with the detect phase: a row it says will be released is a
    row the next reconcile tick releases, and anything else pages.
    """

    def test_releasable_review_park(self) -> None:
        assert gate_recipe_will_release(
            _make_task(), _clean_result(), _SEAM1_CLIENTS, _config()
        )

    def test_releasable_plan_park(self) -> None:
        assert gate_recipe_will_release(
            _make_task(stage=Stage.PLAN), _plan_result(), _SEAM1_CLIENTS, _config()
        )

    @pytest.mark.parametrize(
        ("label", "task_kwargs", "last_result", "config_kwargs"),
        [
            ("no sentinel", {}, None, {}),
            ("not an approval gate", {}, {"status": "blocked"}, {}),
            ("degraded review health", {}, "degraded", {}),
            ("review gate on an off-stage row", {"stage": Stage.PLAN}, "review", {}),
            ("forbidden-area plan", {"stage": Stage.PLAN}, "forbidden_plan", {}),
            ("plan gate on an off-stage row", {}, "plan", {}),
            ("master switch off", {}, "review", {"gate_recipes_enabled": False}),
        ],
    )
    def test_reasons_to_page(
        self,
        label: str,
        task_kwargs: dict[str, Any],
        last_result: str | dict[str, object] | None,
        config_kwargs: dict[str, Any],
    ) -> None:
        assert label
        results: dict[str, dict[str, object]] = {
            "degraded": _clean_result(recommendation="EXIT_FOR_HUMAN_REVIEW"),
            "review": _clean_result(),
            "forbidden_plan": _plan_result(forbidden_touched=True),
            "plan": _plan_result(),
        }
        resolved = results[last_result] if isinstance(last_result, str) else last_result
        assert not gate_recipe_will_release(
            _make_task(**task_kwargs),
            resolved,
            _SEAM1_CLIENTS,
            _config(**config_kwargs),
        )

    def test_review_row_with_a_finalize_hold_pages(self) -> None:
        """The automatic approve always declines a held row, so it is never
        released: routing must page for it rather than wait on the recipe."""
        assert not gate_recipe_will_release(
            _make_task(hold_finalize="manual"),
            _clean_result(),
            _SEAM1_CLIENTS,
            _config(),
        )

    def test_held_review_row_is_not_detected(self) -> None:
        """Detect skips a held row: acting on it would only emit another
        GATE_AUTO_APPROVE_HELD every reconcile tick."""
        state = CwState(sessions=[_make_session(last_result=_clean_result())])

        assert (
            _detect_auto_approve_review(
                state,
                [_make_task(hold_finalize="manual")],
                clients=_SEAM1_CLIENTS,
                config=_config(),
            )
            == []
        )

    def test_lane_opt_out_pages(self) -> None:
        clients = {
            "acme": ClientConfig(
                name="acme",
                workspace_path=Path("/tmp/ws"),
                default_branch="main",
                lanes=[
                    LaneConfig(
                        name="default",
                        gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: False},
                    )
                ],
            )
        }
        assert not gate_recipe_will_release(
            _make_task(), _clean_result(), clients, _config()
        )


_RECIPE_REVIEWED_SHA = "9" * 40


def _scope_result(files: object, lines_actual: object) -> dict[str, Any]:
    result = _clean_result()
    result["scope"]["files"] = files
    result["scope"]["lines_actual"] = lines_actual
    return result


def _codex_marker_large_result() -> dict[str, Any]:
    """Large by plan marker, small measured numbers, no hint (#2767 R6)."""
    result = _scope_result(3, 40)
    result["review"]["agents_run"] = 3
    return result


class TestReviewTierVerified:
    """#2767 (R6): the review recipe releases only a large tier it re-derives
    from the row hint and the sentinel's measured numbers (no plan marker)."""

    @pytest.mark.parametrize(
        ("files", "lines_actual"), [(11, 10), (3, 501), (17, 1280)]
    )
    def test_true_for_large_numbers_without_hint(
        self, files: int, lines_actual: int
    ) -> None:
        assert _review_tier_verified(_scope_result(files, lines_actual), _make_task())

    @pytest.mark.parametrize(("files", "lines_actual"), [(10, 500), (1, 2)])
    def test_false_for_small_numbers(self, files: int, lines_actual: int) -> None:
        assert not _review_tier_verified(
            _scope_result(files, lines_actual), _make_task()
        )

    def test_false_for_small_hint_with_large_numbers(self) -> None:
        assert not _review_tier_verified(
            _scope_result(17, 1280), _make_task(scope_hint="small")
        )

    @pytest.mark.parametrize(
        ("files", "lines_actual"),
        [(None, 1280), (17, None), (True, 1280), (17, True), ("17", 1280)],
    )
    def test_false_for_missing_or_malformed_numbers(
        self, files: object, lines_actual: object
    ) -> None:
        assert not _review_tier_verified(
            _scope_result(files, lines_actual), _make_task()
        )

    @pytest.mark.parametrize("last_result", [None, {"status": "x"}, {"scope": 1}])
    def test_false_without_a_scope_block(self, last_result: object) -> None:
        assert not _review_tier_verified(last_result, _make_task())

    def test_codex_marker_large_park_is_left_for_the_orchestrator(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Detect yields nothing, will-release agrees, and an act on a
        hand-built candidate leaves the row parked."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        result = _codex_marker_large_result()
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        state = CwState(sessions=[_make_session(last_result=result)])
        save_state(state)

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )
        assert not gate_recipe_will_release(task, result, _SEAM1_CLIENTS, _config())
        candidate = GateRecipeCandidate(
            ticket_id="GEN-1",
            client="acme",
            lane=task.lane,
            recipe=RECIPE_AUTO_APPROVE_REVIEW,
            evidence={},
            session_id="sess-1",
        )
        assert call_and_drain(_act_auto_approve_review, [candidate], now=_NOW) == []
        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.BLOCKED_ON_USER
        assert row.stage == Stage.REVIEW
        assert row.review_approver_kind is None

    def test_verified_large_release_stamps_recipe_and_reviewed_sha(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        result = _clean_result()
        result["review"]["reviewed_sha"] = _RECIPE_REVIEWED_SHA
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=result)]))

        assert gate_recipe_will_release(task, result, _SEAM1_CLIENTS, _config())
        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == ["GEN-1"]
        row = load_dev_queue().tasks[0]
        assert row.stage == Stage.FINALIZE
        assert row.review_approver_kind == "recipe"
        assert row.review_approved_sha == _RECIPE_REVIEWED_SHA
        assert row.review_approved_at is not None

    def test_finalize_stage_review_pending_row_is_never_a_candidate(self) -> None:
        task = _make_task(stage=Stage.FINALIZE)
        state = CwState(sessions=[_make_session(last_result=_clean_result())])

        assert (
            _detect_auto_approve_review(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )
        assert not gate_recipe_will_release(
            task, _clean_result(), _SEAM1_CLIENTS, _config()
        )


class TestMasterSwitch:
    def test_disabled_is_full_noop(self, tmp_config_dir: Path, tmp_path: Path) -> None:
        from cw.events import read_events

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        recovered = call_and_drain(
            run_gate_recipes,
            now=_NOW,
            config=_config(gate_recipes_enabled=False),
            plan_probes=PlanProbes(),
        )

        assert recovered == []
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert store.tasks[0].stage == Stage.REVIEW
        events = read_events(
            consumer="test-gate-disabled-noop",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        assert events == []


class TestPerLaneYamlDisablement:
    """Per-lane disablement resolved through the real load_effective_clients()
    -> YAML-parse path, not just hand-built ClientConfig objects.

    TestMasterSwitchVsLane covers the same tier-2 behavior by calling
    _detect_* directly against an in-memory clients dict, which never
    exercises LaneConfig(gate_recipes=...) deserialization from YAML. These
    tests close that gap by driving the real run_gate_recipes() entry point."""

    def test_run_gate_recipes_skips_lane_with_recipe_disabled_in_yaml(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        config_dir = tmp_config_dir / ".config" / "cw"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "clients.yaml").write_text(
            f"clients:\n  acme:\n    workspace_path: {tmp_path}\n"
            "    default_branch: main\n"
            "    lanes:\n"
            "      - name: default\n"
            "        gate_recipes:\n"
            "          auto_approve_clean_review: false\n"
            "          auto_adopt_clean_plan: false\n"
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == []
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def test_run_gate_recipes_fires_only_yaml_enabled_lane(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        config_dir = tmp_config_dir / ".config" / "cw"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "clients.yaml").write_text(
            f"clients:\n  acme:\n    workspace_path: {tmp_path}\n"
            "    default_branch: main\n"
            "    lanes:\n"
            "      - name: default\n"
            "        gate_recipes:\n"
            "          auto_approve_clean_review: false\n"
            "      - name: fastlane\n"
            "        gate_recipes:\n"
            "          auto_approve_clean_review: true\n"
        )
        task_off = _make_task(ticket_id="GEN-A", lane="default", session_id="sess-a")
        task_on = _make_task(ticket_id="GEN-B", lane="fastlane", session_id="sess-b")
        save_dev_queue(DevQueueStore(tasks=[task_off, task_on]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        ticket_id="GEN-A",
                        session_id="sess-a",
                        last_result=_clean_result(),
                    ),
                    _make_session(
                        ticket_id="GEN-B",
                        session_id="sess-b",
                        last_result=_clean_result(),
                    ),
                ]
            )
        )

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == ["GEN-B"]


class TestRunApprove:
    def test_approves_clean_review_like_human(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The recipe advances the ticket exactly as a human approve would:
        REVIEW/BLOCKED_ON_USER -> FINALIZE/PENDING, session_id cleared."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == ["GEN-1"]
        store = load_dev_queue()
        approved = store.tasks[0]
        assert approved.status == QueueItemStatus.PENDING
        assert approved.stage == Stage.FINALIZE
        assert approved.session_id is None

    def test_approves_both_when_two_clients_share_a_ticket_id(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """ticket_id is a per-repo GitHub issue number, not globally unique —
        two different clients can legitimately have a clean candidate that
        shares the same ticket_id. Both must fire independently; neither
        should silently collide/drop the other (regression test for keying
        the act-phase dedup on (ticket_id, client), not ticket_id alone)."""
        acme_ws = tmp_path / "acme"
        beta_ws = tmp_path / "beta"
        acme_ws.mkdir()
        beta_ws.mkdir()
        write_clients_yaml(
            ClientSpec("acme", acme_ws, default_branch="main", lanes=_GATE_LANES),
            ClientSpec("beta", beta_ws, default_branch="main", lanes=_GATE_LANES),
        )
        acme_task = _make_task(ticket_id="GEN-1", client="acme", session_id="sess-a")
        beta_task = _make_task(ticket_id="GEN-1", client="beta", session_id="sess-b")
        save_dev_queue(DevQueueStore(tasks=[acme_task, beta_task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        ticket_id="GEN-1",
                        client="acme",
                        session_id="sess-a",
                        last_result=_clean_result(),
                    ),
                    _make_session(
                        ticket_id="GEN-1",
                        client="beta",
                        session_id="sess-b",
                        last_result=_clean_result(),
                    ),
                ]
            )
        )

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert sorted(recovered) == ["GEN-1", "GEN-1"]
        store = load_dev_queue()
        by_client = {t.client: t for t in store.tasks}
        assert by_client["acme"].stage == Stage.FINALIZE
        assert by_client["beta"].stage == Stage.FINALIZE

    def test_event_payload_sources_from_reloaded_state(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Checks the emitted event's payload content and that exactly one
        fires. For the event-survives-a-failed-mutation ordering guarantee
        itself, see TestActApproveFailure — this test alone doesn't prove
        emit-before-mutation ordering since both already succeeded here."""
        from cw.events import read_events

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(lane="fastlane")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        events = read_events(
            consumer="test-gate-approve-event",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["ticket_id"] == "GEN-1"
        assert payload["client"] == "acme"
        assert payload["lane"] == "fastlane"
        assert payload["session_id"] == "sess-1"
        assert payload["recipe"] == RECIPE_AUTO_APPROVE_REVIEW
        assert payload["predicate_snapshot"] == {
            "must_fix_initial": 0,
            "deferred": 0,
            "recommendation": "PROCEED",
            "forbidden_touched": False,
            "agents_run": 1,
        }
        assert events[0].correlation_id == "GEN-1"

    def test_comment_enqueued_on_success(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        (produced,) = entries_for("acme")
        assert produced.entry.ticket == "GEN-1"
        body = _gate_entry(produced, slug=_APPROVE_SLUG)
        assert "auto_approve_clean_review" in body
        assert "must_fix_initial: 0" in body
        assert "recommendation: PROCEED" in body
        assert "forbidden_touched: False" in body
        assert "agents_run: 1" in body

    def test_comment_is_queued_and_enqueued_only_when_the_sink_drains(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#1232: the approve lands under the lock but the comment is only
        queued on the caller's post-lock sink; it reaches the outbox when the
        sink drains."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        save_dev_queue(DevQueueStore(tasks=[_make_task()]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))
        deferred = DeferredReconcileJobs()

        approved = run_gate_recipes(
            now=_NOW, config=_config(), deferred=deferred, plan_probes=PlanProbes()
        )

        assert approved == ["GEN-1"]
        assert load_dev_queue().tasks[0].stage == Stage.FINALIZE
        assert [job.label for job in deferred.post_lock] == [
            f"gate_comment:{RECIPE_AUTO_APPROVE_REVIEW}:acme:GEN-1"
        ]
        assert entries_for("acme") == []

        run_post_lock_jobs(deferred)

        (produced,) = entries_for("acme", ticket="GEN-1", producer="gate-recipe")
        _gate_entry(produced, slug=_APPROVE_SLUG)

    def test_enqueue_failure_is_swallowed_and_logged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))
        monkeypatch.setattr(
            "cw.reconcile.gate_recipe_comments.enqueue_prose",
            lambda *_a, **_k: EnqueueOutcome(None, False, SKIP_ENQUEUE_FAILED),
        )

        with caplog.at_level("WARNING"):
            recovered = call_and_drain(
                run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
            )

        # Approve still stands despite the comment enqueue failing.
        assert recovered == ["GEN-1"]
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.FINALIZE
        assert (
            "gate_recipe_comment_enqueue_failed ticket=GEN-1 client=acme "
            f"reason={SKIP_ENQUEUE_FAILED}"
        ) in caplog.text
        assert entries_for("acme") == []

    def test_a_duplicate_enqueue_is_not_logged_as_a_failure(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A retry of the same session and body dedups on the marker, which is
        the drain's idempotence working, not a failure to warn about."""
        from cw.reconcile.gate_recipe_comments import post_auto_approve_comment

        snapshot = _clean_review_snapshot(_clean_result())
        assert snapshot is not None

        with caplog.at_level("WARNING"):
            for _ in range(2):
                post_auto_approve_comment(
                    "GEN-1",
                    snapshot,
                    client="acme",
                    session_id="sess-1",
                    recipe=RECIPE_AUTO_APPROVE_REVIEW,
                )

        assert len(entries_for("acme")) == 1
        assert "gate_recipe_comment_enqueue_failed" not in caplog.text

    def test_comment_enqueued_for_the_task_client_with_two_clients(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """#1279: the audit comment is enqueued for the task's client (acme),
        not for a second configured client."""
        acme_ws = tmp_path / "acme"
        beta_ws = tmp_path / "beta"
        acme_ws.mkdir()
        beta_ws.mkdir()
        write_clients_yaml(
            ClientSpec("acme", acme_ws, default_branch="main", lanes=_GATE_LANES),
            ClientSpec("beta", beta_ws, default_branch="main", lanes=_GATE_LANES),
        )
        task = _make_task()  # client="acme"
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        approved = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert approved == ["GEN-1"]
        assert len(entries_for("acme")) == 1
        assert entries_for("beta") == []

    def test_linear_client_enqueues_and_launches_no_gh(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """RFC 0019 O3b: a Linear client's gate comment is queued like any
        other, because the drain, not this call, picks the tracker. No gh
        process is launched by the comment step."""
        from tests._shared.cli_preflight import _write_project_config_yaml

        _write_project_config_yaml(
            tmp_path, "tracking:\n  primary:\n    system: linear\n"
        )
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))
        gh = FakeGhCli().install(monkeypatch)

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == ["GEN-1"]
        (produced,) = entries_for("acme")
        assert "auto_approve_clean_review" in _gate_entry(produced, slug=_APPROVE_SLUG)
        assert gh.records == []

    def test_two_auto_approves_of_one_ticket_with_equal_counts_make_two_entries(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Two releases of one ticket in different sessions carry the same
        counts, hence the same body, so only the session id in the marker keeps
        the second from deduping away."""
        from cw.reconcile.gate_recipe_comments import post_auto_approve_comment

        snapshot = _clean_review_snapshot(_clean_result())
        assert snapshot is not None

        for session_id in ("sess-1", "sess-2"):
            post_auto_approve_comment(
                "GEN-1",
                snapshot,
                client="acme",
                session_id=session_id,
                recipe=RECIPE_AUTO_APPROVE_REVIEW,
            )

        first, second = entries_for("acme", ticket="GEN-1")
        body_one = _gate_entry(first, slug=_APPROVE_SLUG, session_id="sess-1")
        body_two = _gate_entry(second, slug=_APPROVE_SLUG, session_id="sess-2")
        assert body_one == body_two
        assert first.entry.marker != second.entry.marker

    def test_outbox_disabled_client_still_enqueues(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """``outbox.enabled: false`` stops the tick's drain, not the enqueue:
        the comment waits in the outbox."""
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path,
                default_branch="main",
                lanes=_GATE_LANES,
                extra={"outbox": {"enabled": False}},
            )
        )
        save_dev_queue(DevQueueStore(tasks=[_make_task()]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == ["GEN-1"]
        (produced,) = entries_for("acme")
        _gate_entry(produced, slug=_APPROVE_SLUG)

    def test_comment_skipped_for_dangling_client(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#1279 R7: at the post-lock comment step, a client absent from the
        (populated) clients dict passed to the act phase → comment skipped
        (logged), never posted with an unscoped cwd. The approve itself still
        stands (client resolves on disk for _approve_ticket_locked)."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()  # client="acme"
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        candidate = GateRecipeCandidate(
            ticket_id="GEN-1",
            client="acme",
            lane="default",
            recipe=RECIPE_AUTO_APPROVE_REVIEW,
            evidence={
                "must_fix_initial": 0,
                "deferred": 0,
                "recommendation": "PROCEED",
                "forbidden_touched": False,
            },
            session_id="sess-1",
        )
        # Populated dict missing acme → acme is dangling from the act phase's view.
        clients_without_acme = {
            "beta": ClientConfig(
                name="beta", workspace_path=tmp_path, default_branch="main"
            )
        }

        deferred = DeferredReconcileJobs()

        with caplog.at_level("WARNING"):
            approved = call_and_drain(
                _act_auto_approve_review,
                [candidate],
                now=_NOW,
                clients=clients_without_acme,
                deferred=deferred,
            )

        # Approve stands (get_client reads acme off disk), comment is skipped
        # at defer time: nothing is queued for after the lock (#1232).
        assert approved == ["GEN-1"]
        assert deferred.post_lock == []
        assert entries_for("acme") == []
        assert any(
            "gate_recipe_comment_skipped" in rec.message for rec in caplog.records
        )


class TestActApproveFailure:
    def test_event_survives_a_failed_mutation_and_no_comment_is_posted(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Proves the event-before-mutation ordering actually matters: even
        when the mutation itself raises, the already-recorded GATE_AUTO_APPROVED
        event is not rolled back (durable audit trail) — but the ticket is NOT
        approved, and no audit comment is posted for a mutation that never
        landed. This is the coverage a passing "both happened" assertion alone
        cannot provide. Also asserts GATE_AUTO_APPROVE_FAILED is emitted as a
        durable correction, so GATE_AUTO_APPROVED never stands alone on the
        operator channel as an uncorrected false-positive "approved" signal."""
        from cw.events import read_events
        from cw.exceptions import ApproveGateError

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        boom_msg = "boom"

        def _boom(*_a: Any, **_k: Any) -> None:
            raise ApproveGateError(boom_msg)

        monkeypatch.setattr("cw.reconcile.gate_recipes._approve_ticket_locked", _boom)

        with caplog.at_level("WARNING"):
            recovered = call_and_drain(
                run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
            )

        assert recovered == []
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert store.tasks[0].stage == Stage.REVIEW
        assert store.tasks[0].gate_recipe_failed_at == _NOW
        events = read_events(
            consumer="test-gate-approve-failure",
            event_types=[
                OrchestratorEventType.GATE_AUTO_APPROVED,
                OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
            ],
        )
        approved_events = [
            e for e in events if e.type == OrchestratorEventType.GATE_AUTO_APPROVED
        ]
        failed_events = [
            e
            for e in events
            if e.type == OrchestratorEventType.GATE_AUTO_APPROVE_FAILED
        ]
        assert len(approved_events) == 1
        assert len(failed_events) == 1
        failed_payload = failed_events[0].payload
        assert failed_payload["ticket_id"] == "GEN-1"
        assert failed_payload["client"] == "acme"
        assert boom_msg in failed_payload["error"]
        assert failed_events[0].correlation_id == "GEN-1"
        assert approved_events[0].payload["ticket_id"] == "GEN-1"
        assert entries_for("acme") == []
        assert any("GEN-1" in rec.message for rec in caplog.records)

    def test_force_hold_armed_between_detect_and_act_emits_held_event(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
    ) -> None:
        """RFC 0011 A3 (#1160): when the row carries an armed force hold, the
        reactor's automatic _approve_ticket_locked call declines to approve.
        GATE_AUTO_APPROVED is already durable by then, so a GATE_AUTO_APPROVE_HELD
        correction is emitted, the row is left exactly as parked, the ticket is
        NOT reported as approved, and no audit comment is posted for an approval
        that never landed."""
        from cw.events import read_events

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        state = CwState(sessions=[_make_session(last_result=_clean_result())])
        save_state(state)
        candidates = _detect_auto_approve_review(
            state, [task], clients=_SEAM1_CLIENTS, config=_config()
        )
        assert len(candidates) == 1
        # The hold is armed after detect, inside the detect-to-act race window.
        held = load_dev_queue()
        held.tasks[0].hold_finalize = "manual"
        save_dev_queue(held)

        recovered = call_and_drain(_act_auto_approve_review, candidates, now=_NOW)

        assert recovered == []
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert store.tasks[0].stage == Stage.REVIEW
        events = read_events(
            consumer="test-gate-approve-held",
            event_types=[
                OrchestratorEventType.GATE_AUTO_APPROVED,
                OrchestratorEventType.GATE_AUTO_APPROVE_HELD,
            ],
        )
        approved_events = [
            e for e in events if e.type == OrchestratorEventType.GATE_AUTO_APPROVED
        ]
        held_events = [
            e for e in events if e.type == OrchestratorEventType.GATE_AUTO_APPROVE_HELD
        ]
        assert len(approved_events) == 1
        assert len(held_events) == 1
        held_payload = held_events[0].payload
        assert held_payload["ticket_id"] == "GEN-1"
        assert held_payload["client"] == "acme"
        assert held_payload["recipe"] == RECIPE_AUTO_APPROVE_REVIEW
        assert held_events[0].correlation_id == "GEN-1"
        assert entries_for("acme") == []

    def test_latched_failure_does_not_refire_on_the_next_tick(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression test for the repeat-forever bug: without the
        gate_recipe_failed_at latch, a persisting failure (task stays
        BLOCKED_ON_USER, predicate still holds, nothing about the episode
        changes) would re-detect and re-emit both GATE_AUTO_APPROVED and
        GATE_AUTO_APPROVE_FAILED on every single reconcile tick forever. The
        latch stamped by the first failing tick must suppress every
        subsequent tick until something about the episode actually changes."""
        from cw.events import read_events
        from cw.exceptions import ApproveGateError

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        boom_msg = "boom"

        def _boom(*_a: Any, **_k: Any) -> None:
            raise ApproveGateError(boom_msg)

        monkeypatch.setattr("cw.reconcile.gate_recipes._approve_ticket_locked", _boom)

        first_tick = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )
        second_tick = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert first_tick == []
        assert second_tick == []
        events = read_events(
            consumer="test-gate-latch-no-refire",
            event_types=[
                OrchestratorEventType.GATE_AUTO_APPROVED,
                OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
            ],
        )
        # Exactly one of each — the second tick's detect phase excluded the
        # latched row entirely, so neither event fired a second time. Split
        # by type (not just a combined count) so a regression that fired 2x
        # one type and 0x the other would still be caught.
        approved = [
            e for e in events if e.type == OrchestratorEventType.GATE_AUTO_APPROVED
        ]
        failed = [
            e
            for e in events
            if e.type == OrchestratorEventType.GATE_AUTO_APPROVE_FAILED
        ]
        assert len(approved) == 1
        assert len(failed) == 1

    def test_latch_clears_on_next_status_transition(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Once a human (or any status-transition call site) acts on the
        ticket, transition_task_status unconditionally clears the latch — a
        fresh episode always starts clean, matching the escalation-latch
        precedent."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(gate_recipe_failed_at=_NOW)
        save_dev_queue(DevQueueStore(tasks=[task]))

        from cw.dev_queue import cancel_ticket

        cancel_ticket("GEN-1", "acme")

        store = load_dev_queue()
        assert store.tasks[0].gate_recipe_failed_at is None

    def test_duplicate_blocked_rows_stamp_the_newest_not_the_stale_one(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end regression test for the duplicate-row resolution-
        consistency fix: two BLOCKED_ON_USER rows share (ticket_id, client)
        (a legitimate scenario per add_ticket's dedup guard, which only blocks
        re-insertion for PENDING/RUNNING/terminal-matching rows, not
        BLOCKED_ON_USER). Both the act loop's own lookup and the failure-path
        stamp helper must resolve to the SAME (newest) physical row, not
        silently diverge and latch the wrong one."""
        from cw.exceptions import ApproveGateError

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        older = _make_task(
            session_id="sess-old", created_at=datetime(2026, 7, 1, tzinfo=UTC)
        )
        newer = _make_task(
            session_id="sess-new", created_at=datetime(2026, 7, 8, tzinfo=UTC)
        )
        save_dev_queue(DevQueueStore(tasks=[older, newer]))
        save_state(
            CwState(
                sessions=[
                    _make_session(session_id="sess-old", last_result=_clean_result()),
                    _make_session(session_id="sess-new", last_result=_clean_result()),
                ]
            )
        )

        boom_msg = "boom"

        def _boom(*_a: Any, **_k: Any) -> None:
            raise ApproveGateError(boom_msg)

        monkeypatch.setattr("cw.reconcile.gate_recipes._approve_ticket_locked", _boom)

        call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        store = load_dev_queue()
        by_session = {t.session_id: t for t in store.tasks}
        assert by_session["sess-new"].gate_recipe_failed_at == _NOW
        assert by_session["sess-old"].gate_recipe_failed_at is None

    def test_recipe_does_not_clear_a_newer_awaiting_signoff_duplicate(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """RFC 0009 / #1083 regression: when a resolved BLOCKED_ON_USER row A
        coexists with a strictly-newer AWAITING_OPERATOR_SIGNOFF duplicate B for
        the same (ticket_id, client), the recipe must approve the exact row A it
        validated — NOT let _approve_ticket_locked re-resolve to row B (which
        _find_ticket would pick, since _APPROVABLE_STATUSES pools both statuses
        newest-wins) and blindly clear a signoff gate the recipe never checked.
        Exercises the real _approve_ticket_locked (no monkeypatch)."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        row_a = _make_task(
            session_id="sess-old",
            stage=Stage.REVIEW,
            created_at=datetime(2026, 7, 1, tzinfo=UTC),
        )
        row_b = _make_task(
            session_id="sess-new",
            status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            stage=Stage.REVIEW,
            created_at=datetime(2026, 7, 8, tzinfo=UTC),
        )
        save_dev_queue(DevQueueStore(tasks=[row_a, row_b]))
        save_state(
            CwState(
                sessions=[
                    _make_session(session_id="sess-old", last_result=_clean_result())
                ]
            )
        )

        approved = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        store = load_dev_queue()
        # Key on created_at (stable identity): the approved row's session_id is
        # cleared to None by _advance_task_pointer, so session_id can't identify
        # both rows post-approve.
        by_created = {t.created_at: t for t in store.tasks}
        row_b = by_created[datetime(2026, 7, 8, tzinfo=UTC)]
        row_a = by_created[datetime(2026, 7, 1, tzinfo=UTC)]
        # Row B's signoff gate is untouched — NOT advanced/completed.
        assert row_b.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert row_b.stage == Stage.REVIEW
        assert row_b.session_id == "sess-new"
        # Row A is the one approved: review -> finalize PENDING.
        assert row_a.stage == Stage.FINALIZE
        assert row_a.status == QueueItemStatus.PENDING
        assert approved == ["GEN-1"]

    def test_mixed_outcome_batch_does_not_revert_the_successful_candidate(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression test for the stale-outer-snapshot clobber risk flagged
        against _stamp_gate_recipe_failure: when one candidate in a batch
        succeeds and a LATER candidate in the same _act_auto_approve_review
        call fails, the failure-path stamp (a fresh load/save round-trip)
        must not silently revert the earlier candidate's already-persisted
        approve by writing through the loop's stale pre-loop-hoisted
        snapshot."""
        from cw.exceptions import ApproveGateError

        acme_ws = tmp_path / "acme"
        beta_ws = tmp_path / "beta"
        acme_ws.mkdir()
        beta_ws.mkdir()
        write_clients_yaml(
            ClientSpec("acme", acme_ws, default_branch="main", lanes=_GATE_LANES),
            ClientSpec("beta", beta_ws, default_branch="main", lanes=_GATE_LANES),
        )
        acme_task = _make_task(ticket_id="GEN-1", client="acme", session_id="sess-a")
        beta_task = _make_task(ticket_id="GEN-1", client="beta", session_id="sess-b")
        save_dev_queue(DevQueueStore(tasks=[acme_task, beta_task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        ticket_id="GEN-1",
                        client="acme",
                        session_id="sess-a",
                        last_result=_clean_result(),
                    ),
                    _make_session(
                        ticket_id="GEN-1",
                        client="beta",
                        session_id="sess-b",
                        last_result=_clean_result(),
                    ),
                ]
            )
        )

        from cw.dev_queue import _approve_ticket_locked as real_approve_locked

        boom_msg = "boom"

        def _fail_beta_only(
            ticket_id: str, client: str, *, resolved_task: TicketTask | None = None
        ) -> dict[str, str | bool | None]:
            if client == "beta":
                raise ApproveGateError(boom_msg)
            return real_approve_locked(ticket_id, client, resolved_task=resolved_task)

        monkeypatch.setattr(
            "cw.reconcile.gate_recipes._approve_ticket_locked", _fail_beta_only
        )

        call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        store = load_dev_queue()
        by_client = {t.client: t for t in store.tasks}
        # acme's successful approve must survive beta's later failure/stamp.
        assert by_client["acme"].stage == Stage.FINALIZE
        assert by_client["acme"].status == QueueItemStatus.PENDING
        assert by_client["beta"].status == QueueItemStatus.BLOCKED_ON_USER
        assert by_client["beta"].gate_recipe_failed_at == _NOW

    def test_stamp_on_missing_row_is_a_noop(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """The row can vanish between the failed mutation and the stamp call
        (e.g. a concurrent delete) — _stamp_gate_recipe_failure must not raise,
        just skip silently, mirroring the act-loop's own task-is-None guard."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        save_dev_queue(DevQueueStore(tasks=[]))

        _stamp_gate_recipe_failure("GEN-1", "acme", now=_NOW)

        assert load_dev_queue().tasks == []


class TestFindBlockedTask:
    def test_resolves_the_only_match(self) -> None:
        task = _make_task()
        store = DevQueueStore(tasks=[task])

        found = _find_blocked_task(store, "GEN-1", "acme")

        assert found is task

    def test_returns_none_when_no_match(self) -> None:
        store = DevQueueStore(tasks=[])

        assert _find_blocked_task(store, "GEN-1", "acme") is None

    def test_ignores_non_blocked_status_rows(self) -> None:
        task = _make_task(status=QueueItemStatus.PENDING)
        store = DevQueueStore(tasks=[task])

        assert _find_blocked_task(store, "GEN-1", "acme") is None

    def test_duplicate_rows_resolve_to_newest_blocked_on_user(self) -> None:
        """Regression test (Data Safety cycle-3 finding): a naive first-match
        lookup could resolve a duplicate (ticket_id, client) row differently
        than dev_queue._find_ticket's tie-break, silently latching or
        re-validating the wrong physical row. _find_blocked_task must mirror
        that tie-break (newest created_at wins) for the BLOCKED_ON_USER tier
        it operates on."""
        older = _make_task(
            session_id="sess-old", created_at=datetime(2026, 7, 1, tzinfo=UTC)
        )
        newer = _make_task(
            session_id="sess-new", created_at=datetime(2026, 7, 8, tzinfo=UTC)
        )
        store = DevQueueStore(tasks=[older, newer])

        found = _find_blocked_task(store, "GEN-1", "acme")

        assert found is newer
        assert found.session_id == "sess-new"


class TestActRecheckRace:
    def test_stale_candidate_predicate_fails_at_act(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """A candidate produced at detect time but whose last_result no longer
        satisfies the predicate at act time is skipped: no event, no mutation."""
        from cw.events import read_events

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        # Persist a state where the predicate NO LONGER holds (health degraded),
        # simulating a concurrent mutation between detect and act.
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        last_result=_clean_result(
                            recommendation="EXIT_FOR_HUMAN_REVIEW"
                        )
                    )
                ]
            )
        )
        stale_candidate = GateRecipeCandidate(
            ticket_id="GEN-1",
            client="acme",
            lane="default",
            recipe=RECIPE_AUTO_APPROVE_REVIEW,
            evidence={
                "must_fix_initial": 0,
                "deferred": 0,
                "recommendation": "PROCEED",
                "forbidden_touched": False,
            },
            session_id="sess-1",
        )

        recovered = call_and_drain(
            _act_auto_approve_review, [stale_candidate], now=_NOW
        )

        assert recovered == []
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert store.tasks[0].stage == Stage.REVIEW
        events = read_events(
            consumer="test-gate-race",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        assert events == []

    def test_empty_candidates_is_noop(self) -> None:
        assert call_and_drain(_act_auto_approve_review, [], now=_NOW) == []

    def _stale_candidate(self) -> GateRecipeCandidate:
        return GateRecipeCandidate(
            ticket_id="GEN-1",
            client="acme",
            lane="default",
            recipe=RECIPE_AUTO_APPROVE_REVIEW,
            evidence={
                "must_fix_initial": 0,
                "deferred": 0,
                "recommendation": "PROCEED",
                "forbidden_touched": False,
            },
            session_id="sess-1",
        )

    def test_not_blocked_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Row no longer BLOCKED_ON_USER at act time (e.g. concurrent advance)."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(status=QueueItemStatus.PENDING)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        assert (
            call_and_drain(
                _act_auto_approve_review, [self._stale_candidate()], now=_NOW
            )
            == []
        )

    def test_row_deleted_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Row removed from the dev-queue store entirely between detect and act
        (the ``task is None`` half of the lookup's skip condition — distinct
        from the ``test_not_blocked_at_act_skips`` case above, which only
        flips ``status`` and never removes the row from ``store.tasks``)."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        assert (
            call_and_drain(
                _act_auto_approve_review, [self._stale_candidate()], now=_NOW
            )
            == []
        )

    def test_session_id_cleared_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Row's session_id cleared between detect and act."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(session_id=None)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))

        assert (
            call_and_drain(
                _act_auto_approve_review, [self._stale_candidate()], now=_NOW
            )
            == []
        )

    def test_session_gone_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Session record pruned between detect and act."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(session_id="sess-1")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        assert (
            call_and_drain(
                _act_auto_approve_review, [self._stale_candidate()], now=_NOW
            )
            == []
        )


class TestCommentEnqueueRefused:
    """A refused enqueue is logged with its reason; the approval stands.

    Replaces the old gh non-zero-return test: no gh call is made any more, so
    the failure a comment step can meet is a skipped reason from the producer.
    """

    @pytest.mark.parametrize("reason", ["body_too_long", SKIP_ENQUEUE_FAILED])
    def test_refused_enqueue_is_logged_with_its_reason(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        reason: str,
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task()
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_clean_result())]))
        monkeypatch.setattr(
            "cw.reconcile.gate_recipe_comments.enqueue_prose",
            lambda *_a, **_k: EnqueueOutcome(None, False, reason),
        )

        with caplog.at_level("WARNING"):
            recovered = call_and_drain(
                run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
            )

        assert recovered == ["GEN-1"]  # approve stands despite the refused enqueue
        assert (
            "gate_recipe_comment_enqueue_failed ticket=GEN-1 client=acme "
            f"reason={reason}"
        ) in caplog.text


def test_recipe_constants_are_distinct() -> None:
    """Both recipe keys are defined (P3 wires the second one, #1066)."""
    assert RECIPE_AUTO_APPROVE_REVIEW == "auto_approve_clean_review"
    assert RECIPE_AUTO_ADOPT_PLAN == "auto_adopt_clean_plan"
    assert RECIPE_AUTO_APPROVE_REVIEW != RECIPE_AUTO_ADOPT_PLAN


# --------------------------------------------------------------------------- #
# RFC 0009 P3 — auto_adopt_clean_plan (#1066)
# --------------------------------------------------------------------------- #

# A valid plan-draft fingerprint (64 lowercase hex) the sentinel binds to.
_PLAN_FP = "a" * 64

# The predicate_snapshot a Large, unforbidden plan_pending_approval sentinel
# plus a plan-of-record carrying both plan_body() markers extracts to (R3).
_PLAN_SNAPSHOT: dict[str, object] = {
    "tier": "large",
    "files": 3,
    "lines_estimate": 726,
    "forbidden_touched": False,
    "plan_draft_fingerprint": _PLAN_FP,
    "plan_reviewed": True,
    "plan_spec_reviewed": "2026-07-08 v2",
    "plan_soundness_reviewed": "2026-07-08 v1",
}

# The same plan with no reviewed plan-of-record: still released, but back to
# PLAN for Plan Quality Review rather than on to IMPL.
_UNREVIEWED_PLAN_SNAPSHOT: dict[str, object] = {
    **_PLAN_SNAPSHOT,
    "plan_reviewed": False,
    "plan_spec_reviewed": None,
    "plan_soundness_reviewed": None,
}


def _plan_result(
    status: str = "plan_pending_approval",
    *,
    forbidden_touched: object = False,
    fingerprint: object = _PLAN_FP,
) -> dict[str, Any]:
    """Build a last_result dict for a Large plan-gate sentinel.

    The plan recipe reads ``status``, the ``scope`` block, and the
    ``plan_draft_fingerprint`` the approval is bound to.
    """
    return {
        "status": status,
        "plan_draft_fingerprint": fingerprint,
        "scope": {
            "tier": "large",
            "files": 3,
            "lines_estimate": 726,
            "forbidden_touched": forbidden_touched,
        },
    }


def _assert_released_unreviewed(candidates: list[GateRecipeCandidate]) -> None:
    """A plan with no reviewed plan-of-record is released for re-review."""
    assert len(candidates) == 1
    assert candidates[0].evidence == _UNREVIEWED_PLAN_SNAPSHOT


class TestDetectAdoptPlan:
    def test_detects_clean_plan_pending_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, lane="fastlane")
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        candidates = detect_adopt_plan_prefetched(
            state, [task], clients=_SEAM1_CLIENTS, config=_config()
        )

        assert len(candidates) == 1
        cand = candidates[0]
        assert cand.ticket_id == "GEN-1"
        assert cand.client == "acme"
        assert cand.lane == "fastlane"
        assert cand.recipe == RECIPE_AUTO_ADOPT_PLAN
        assert cand.session_id == "sess-1"
        assert cand.evidence == _PLAN_SNAPSHOT

    @pytest.mark.parametrize(
        ("label", "result_kwargs", "row_kwargs"),
        [
            ("forbidden area touched", {"forbidden_touched": True}, {}),
            ("forbidden_touched missing", {"forbidden_touched": None}, {}),
            ("no draft fingerprint", {"fingerprint": None}, {}),
            ("malformed draft fingerprint", {"fingerprint": "abc123"}, {}),
            ("operator scope_hint large", {}, {"scope_hint": "large"}),
            ("row not at the plan stage", {}, {"stage": Stage.REVIEW}),
            (
                "this exact draft already approved",
                {},
                {"plan_approved_at": _NOW, "plan_approved_fingerprint": _PLAN_FP},
            ),
        ],
    )
    def test_reasons_a_person_is_needed_yield_none(
        self,
        monkeypatch: pytest.MonkeyPatch,
        label: str,
        result_kwargs: dict[str, Any],
        row_kwargs: dict[str, Any],
    ) -> None:
        """Each predicate exclusion keeps the park for the operator.

        The already-approved case is the loop guard: the worker re-parked a
        draft the row already holds an approval for, so releasing it again
        would only re-park it again.
        """
        assert label
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(**{"stage": Stage.PLAN, **row_kwargs})
        session = _make_session(last_result=_plan_result(**result_kwargs))

        assert (
            detect_adopt_plan_prefetched(
                CwState(sessions=[session]),
                [task],
                clients=_SEAM1_CLIENTS,
                config=_config(),
            )
            == []
        )

    def test_approval_for_a_different_draft_does_not_block(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An amended draft re-parked after an earlier approval is released.

        The row's approval is bound to the earlier draft; this draft differs,
        so it is a new plan, not a loop.
        """
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(
            stage=Stage.PLAN,
            plan_approved_at=_NOW,
            plan_approved_fingerprint="b" * 64,
        )
        session = _make_session(last_result=_plan_result())

        candidates = detect_adopt_plan_prefetched(
            CwState(sessions=[session]),
            [task],
            clients=_SEAM1_CLIENTS,
            config=_config(),
        )

        assert len(candidates) == 1

    def test_non_dict_scope_yields_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        result = _plan_result()
        result["scope"] = "not-a-dict"
        session = _make_session(last_result=result)

        assert (
            detect_adopt_plan_prefetched(
                CwState(sessions=[session]),
                [_make_task(stage=Stage.PLAN)],
                clients=_SEAM1_CLIENTS,
                config=_config(),
            )
            == []
        )

    def test_missing_soundness_marker_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(soundness=False))
        task = _make_task(stage=Stage.PLAN)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_missing_spec_marker_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body(spec=False))
        task = _make_task(stage=Stage.PLAN)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_non_plan_pending_status_yields_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        session = _make_session(
            last_result=_plan_result(status="review_pending_approval")
        )
        state = CwState(sessions=[session])

        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_non_blocked_status_yields_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, status=QueueItemStatus.PENDING)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_latched_failure_yields_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, gate_recipe_failed_at=_NOW)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_no_session_id_yields_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, session_id=None)
        state = CwState(sessions=[])

        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_missing_session_yields_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, session_id="ghost")
        state = CwState(sessions=[])

        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_null_last_result_yields_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        session = _make_session(last_result=None)
        state = CwState(sessions=[session])

        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
            == []
        )

    def test_falls_back_to_cw_plan_md_when_tracker_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """R1: tracker-first, `.cw/plan.md` fallback. When the tracker read
        returns None, the recipe falls back to the worktree's plan.md."""
        stub_fetch_plan(monkeypatch, None)
        ws = tmp_path / "ws"
        (ws / ".cw").mkdir(parents=True)
        (ws / ".cw" / "plan.md").write_text(plan_body(), encoding="utf-8")
        task = _make_task(stage=Stage.PLAN, worktree_path=ws)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        candidates = detect_adopt_plan_prefetched(
            state, [task], clients=_SEAM1_CLIENTS, config=_config()
        )

        assert len(candidates) == 1
        assert candidates[0].evidence == _PLAN_SNAPSHOT

    def test_no_worktree_path_when_tracker_returns_none_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A None tracker read AND a None worktree_path leaves no fallback —
        the plan reads as unreviewed rather than raising on Path(None)."""
        stub_fetch_plan(monkeypatch, None)
        task = _make_task(stage=Stage.PLAN, worktree_path=None)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_missing_cw_plan_md_when_tracker_returns_none_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Tracker returns None and the worktree exists but has no
        `.cw/plan.md` on disk — the fallback is unavailable, so the plan reads
        as unreviewed (the ``plan_path.exists()`` False branch)."""
        stub_fetch_plan(monkeypatch, None)
        ws = tmp_path / "ws"
        ws.mkdir()
        task = _make_task(stage=Stage.PLAN, worktree_path=ws)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_tracker_spec_only_body_not_completed_by_cw_plan_md_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """R2: same-source only, no cross-source union. The tracker returns a
        spec-only body (non-None, so the `.cw/plan.md` fallback is never
        consulted); even though plan.md on disk carries BOTH markers, the
        soundness marker is absent from the single body in scope -> read as
        unreviewed. Proves markers are never unioned across tracker + file."""
        stub_fetch_plan(monkeypatch, plan_body(soundness=False))
        ws = tmp_path / "ws"
        (ws / ".cw").mkdir(parents=True)
        (ws / ".cw" / "plan.md").write_text(plan_body(), encoding="utf-8")
        task = _make_task(stage=Stage.PLAN, worktree_path=ws)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_unclosed_marker_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail-closed on a malformed marker: the soundness marker's prefix is
        present but the comment is never closed with ``-->``, so the plan
        reads as unreviewed and no raw plan text leaks into the snapshot as a
        "version"."""
        unclosed_body = (
            "# Plan\n\n"
            "<!-- plan-spec-reviewed: 2026-07-08 v2 -->\n"
            "<!-- plan-soundness-reviewed: 2026-07-08 v1 unterminated, no close"
        )
        stub_fetch_plan(monkeypatch, unclosed_body)
        task = _make_task(stage=Stage.PLAN)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_plan_md_read_error_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A read failure between .exists() and read_text() (permission
        error, file removed mid-read, etc.) degrades to "no plan body" (an
        unreviewed plan) rather than propagating — an unhandled exception would
        abort
        the entire reconcile tick, including the unrelated
        auto_approve_clean_review recipe processed in the same
        run_gate_recipes() call."""
        stub_fetch_plan(monkeypatch, None)
        ws = tmp_path / "ws"
        (ws / ".cw").mkdir(parents=True)
        (ws / ".cw" / "plan.md").write_text(plan_body(), encoding="utf-8")
        task = _make_task(stage=Stage.PLAN, worktree_path=ws)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        read_err_msg = "permission denied"

        def _boom_read_text(_self: Path, encoding: str = "utf-8") -> str:
            raise OSError(read_err_msg)

        monkeypatch.setattr(Path, "read_text", _boom_read_text)

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )

    def test_plan_md_non_utf8_content_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """UnicodeDecodeError is not an OSError subclass, so it needs its
        own dedicated coverage distinct from test_plan_md_read_error_yields_none
        (which only proves the OSError arm). Writes genuinely invalid UTF-8
        bytes to disk rather than monkeypatching, so this exercises the real
        decode failure read_text(encoding="utf-8") raises, not a simulated
        stand-in exception type."""
        stub_fetch_plan(monkeypatch, None)
        ws = tmp_path / "ws"
        (ws / ".cw").mkdir(parents=True)
        (ws / ".cw" / "plan.md").write_bytes(b"\xff\xfe not valid utf-8")
        task = _make_task(stage=Stage.PLAN, worktree_path=ws)
        session = _make_session(last_result=_plan_result())
        state = CwState(sessions=[session])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state, [task], clients=_SEAM1_CLIENTS, config=_config()
            )
        )


class TestRunAdoptPlan:
    def test_adopts_clean_plan_like_human(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The recipe advances the ticket exactly as a human approve would:
        PLAN/BLOCKED_ON_USER -> IMPL/PENDING, session_id cleared."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == ["GEN-1"]
        store = load_dev_queue()
        approved = store.tasks[0]
        assert approved.status == QueueItemStatus.PENDING
        assert approved.stage == Stage.IMPL
        assert approved.session_id is None

    def test_event_payload_and_recipe_name(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.events import read_events

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, lane="fastlane")
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        run_gate_recipes_prefetched(now=_NOW, config=_config())

        events = read_events(
            consumer="test-gate-adopt-event",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["ticket_id"] == "GEN-1"
        assert payload["client"] == "acme"
        assert payload["lane"] == "fastlane"
        assert payload["session_id"] == "sess-1"
        assert payload["recipe"] == RECIPE_AUTO_ADOPT_PLAN
        assert payload["predicate_snapshot"] == _PLAN_SNAPSHOT
        assert events[0].correlation_id == "GEN-1"

    def test_comment_enqueued_best_effort(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        run_gate_recipes_prefetched(now=_NOW, config=_config())

        (produced,) = entries_for("acme")
        assert produced.entry.ticket == "GEN-1"
        body = _gate_entry(produced, slug=_ADOPT_SLUG)
        assert "auto_adopt_clean_plan" in body
        assert "scope: large (3 files, ~726 lines)" in body
        assert "forbidden_touched: False" in body
        assert f"plan_draft_fingerprint: {_PLAN_FP}" in body
        assert "plan_reviewed: True" in body

    def test_unreviewed_plan_is_released_back_to_plan_for_review(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Large park with no reviewed plan-of-record is released, not paged.

        It goes back to PLAN (PENDING) through the #968 same-stage requeue
        with the row-path approval bound to this draft, so the re-dispatched
        plan stage passes Checkpoint 1 and runs Plan Quality Review before
        any implementation starts.
        """
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, None)
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == ["GEN-1"]
        released = load_dev_queue().tasks[0]
        assert released.status == QueueItemStatus.PENDING
        assert released.stage == Stage.PLAN
        assert released.plan_approved_at is not None
        assert released.plan_approved_fingerprint == _PLAN_FP

    def test_review_then_plan_order(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R6: recipe order is review-then-plan, matching constant declaration
        order. One clean-review candidate and one clean-plan candidate both
        fire in one tick; the returned approvals appear in declared order."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        review_task = _make_task(
            ticket_id="GEN-R", session_id="sess-r", stage=Stage.REVIEW
        )
        plan_task = _make_task(ticket_id="GEN-P", session_id="sess-p", stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[review_task, plan_task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        ticket_id="GEN-R",
                        session_id="sess-r",
                        last_result=_clean_result(),
                    ),
                    _make_session(
                        ticket_id="GEN-P",
                        session_id="sess-p",
                        last_result=_plan_result(),
                    ),
                ]
            )
        )

        recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == ["GEN-R", "GEN-P"]

    def test_run_gate_recipes_without_probes_skips_plan_candidates_but_releases_review(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2545: with no plan prefetch the plan row stays parked for the tick
        and no live read runs, while a review candidate in the same call is
        still approved."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment",
            forbidden_plan_fetch(),
        )
        review_task = _make_task(
            ticket_id="GEN-R", session_id="sess-r", stage=Stage.REVIEW
        )
        plan_task = _make_task(ticket_id="GEN-P", session_id="sess-p", stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[review_task, plan_task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        ticket_id="GEN-R",
                        session_id="sess-r",
                        last_result=_clean_result(),
                    ),
                    _make_session(
                        ticket_id="GEN-P",
                        session_id="sess-p",
                        last_result=_plan_result(),
                    ),
                ]
            )
        )

        recovered = call_and_drain(
            run_gate_recipes, now=_NOW, config=_config(), plan_probes=PlanProbes()
        )

        assert recovered == ["GEN-R"]
        plan_row = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-P")
        assert plan_row.status == QueueItemStatus.BLOCKED_ON_USER
        assert plan_row.stage == Stage.PLAN

    def test_enqueue_failure_is_swallowed_and_logged(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed comment enqueue is logged best-effort; the approve stands."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))
        monkeypatch.setattr(
            "cw.reconcile.gate_recipe_comments.enqueue_prose",
            lambda *_a, **_k: EnqueueOutcome(None, False, SKIP_ENQUEUE_FAILED),
        )

        with caplog.at_level("WARNING"):
            recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == ["GEN-1"]
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.IMPL
        assert (
            "gate_recipe_comment_enqueue_failed ticket=GEN-1 client=acme "
            f"reason={SKIP_ENQUEUE_FAILED}"
        ) in caplog.text
        assert entries_for("acme") == []

    def test_unencodable_body_is_logged_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A lone surrogate in the snapshot cannot yield a marker (the digest
        needs UTF-8); the comment step logs it and never raises."""
        from cw.reconcile.gate_recipe_comments import post_auto_adopt_comment

        snapshot: dict[str, object] = {
            **_PLAN_SNAPSHOT,
            "plan_draft_fingerprint": "\ud800",
        }

        with caplog.at_level("WARNING"):
            post_auto_adopt_comment(
                "GEN-1",
                snapshot,
                client="acme",
                session_id="sess-1",
                recipe=RECIPE_AUTO_ADOPT_PLAN,
            )

        assert entries_for("acme") == []
        assert (
            "gate_recipe_comment_enqueue_failed ticket=GEN-1 client=acme "
            f"reason={SKIP_ENQUEUE_FAILED}"
        ) in caplog.text


class TestActAdoptPlanFailure:
    def test_event_survives_failed_mutation_and_no_comment(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Even when the mutation raises, the durable GATE_AUTO_APPROVED event
        is not rolled back, GATE_AUTO_APPROVE_FAILED is emitted as a correction,
        the failure latch is stamped, and no audit comment is posted."""
        from cw.events import read_events
        from cw.exceptions import ApproveGateError

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        boom_msg = "boom"

        def _boom(*_a: Any, **_k: Any) -> None:
            raise ApproveGateError(boom_msg)

        monkeypatch.setattr("cw.reconcile.gate_recipes._approve_ticket_locked", _boom)

        with caplog.at_level("WARNING"):
            recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == []
        store = load_dev_queue()
        assert store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert store.tasks[0].stage == Stage.PLAN
        assert store.tasks[0].gate_recipe_failed_at == _NOW
        events = read_events(
            consumer="test-gate-adopt-failure",
            event_types=[
                OrchestratorEventType.GATE_AUTO_APPROVED,
                OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
            ],
        )
        approved = [
            e for e in events if e.type == OrchestratorEventType.GATE_AUTO_APPROVED
        ]
        failed = [
            e
            for e in events
            if e.type == OrchestratorEventType.GATE_AUTO_APPROVE_FAILED
        ]
        assert len(approved) == 1
        assert len(failed) == 1
        assert approved[0].payload["recipe"] == RECIPE_AUTO_ADOPT_PLAN
        failed_payload = failed[0].payload
        assert failed_payload["ticket_id"] == "GEN-1"
        assert failed_payload["recipe"] == RECIPE_AUTO_ADOPT_PLAN
        assert boom_msg in failed_payload["error"]
        assert entries_for("acme") == []
        assert any("GEN-1" in rec.message for rec in caplog.records)

    def test_latched_failure_does_not_refire(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.events import read_events
        from cw.exceptions import ApproveGateError

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        boom_msg = "boom"

        def _boom(*_a: Any, **_k: Any) -> None:
            raise ApproveGateError(boom_msg)

        monkeypatch.setattr("cw.reconcile.gate_recipes._approve_ticket_locked", _boom)

        first_tick = run_gate_recipes_prefetched(now=_NOW, config=_config())
        second_tick = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert first_tick == []
        assert second_tick == []
        events = read_events(
            consumer="test-gate-adopt-latch",
            event_types=[
                OrchestratorEventType.GATE_AUTO_APPROVED,
                OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
            ],
        )
        approved = [
            e for e in events if e.type == OrchestratorEventType.GATE_AUTO_APPROVED
        ]
        failed = [
            e
            for e in events
            if e.type == OrchestratorEventType.GATE_AUTO_APPROVE_FAILED
        ]
        assert len(approved) == 1
        assert len(failed) == 1


class TestActAdoptRecheckRace:
    def _plan_candidate(self) -> GateRecipeCandidate:
        return GateRecipeCandidate(
            ticket_id="GEN-1",
            client="acme",
            lane="default",
            recipe=RECIPE_AUTO_ADOPT_PLAN,
            evidence=dict(_PLAN_SNAPSHOT),
            session_id="sess-1",
        )

    def test_status_changed_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Row no longer BLOCKED_ON_USER at act time (concurrent advance)."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(stage=Stage.PLAN, status=QueueItemStatus.PENDING)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        assert (
            call_and_drain(_act_auto_adopt_plan, [self._plan_candidate()], now=_NOW)
            == []
        )

    def test_last_result_status_changed_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """In-memory recheck (R5): last_result no longer at the plan gate."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(
            CwState(
                sessions=[
                    _make_session(
                        last_result=_plan_result(status="review_pending_approval")
                    )
                ]
            )
        )

        assert (
            call_and_drain(_act_auto_adopt_plan, [self._plan_candidate()], now=_NOW)
            == []
        )

    def test_row_deleted_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        save_dev_queue(DevQueueStore(tasks=[]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        assert (
            call_and_drain(_act_auto_adopt_plan, [self._plan_candidate()], now=_NOW)
            == []
        )

    def test_session_gone_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[]))

        assert (
            call_and_drain(_act_auto_adopt_plan, [self._plan_candidate()], now=_NOW)
            == []
        )

    def test_session_id_cleared_at_act_skips(
        self, tmp_config_dir: Path, tmp_path: Path
    ) -> None:
        """Row still BLOCKED_ON_USER but its session_id was cleared between
        detect and act (the ``task.session_id is None`` half of the skip)."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(stage=Stage.PLAN, session_id=None)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        assert (
            call_and_drain(_act_auto_adopt_plan, [self._plan_candidate()], now=_NOW)
            == []
        )

    def test_fetch_not_recalled_during_act(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5: the plan-of-record network read is NOT held under the lock. Act
        must reuse candidate.evidence and never re-call
        fetch_approved_plan_comment. Asserts the approve still lands purely
        from in-memory state + the detect-time snapshot."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        calls: list[str] = []
        no_refetch_msg = "fetch must not be re-called during act"

        def _boom_fetch(ticket_id: str, **_k: Any) -> str | None:
            calls.append(ticket_id)
            raise AssertionError(no_refetch_msg)

        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment", _boom_fetch
        )
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        # R3: this trusted gate-recipe call site must pass plan_reviewed=True
        # explicitly so _approve_ticket_locked never triggers its own live
        # _plan_is_reviewed() re-fetch (which would defeat the no-refetch
        # guarantee this test otherwise proves) (#968).
        approve_calls: list[dict[str, Any]] = []
        real_approve = _approve_ticket_locked

        def _spy_approve(*args: Any, **kwargs: Any) -> dict[str, str | bool | None]:
            approve_calls.append(kwargs)
            return real_approve(*args, **kwargs)

        monkeypatch.setattr(
            "cw.reconcile.gate_recipes._approve_ticket_locked", _spy_approve
        )

        recovered = call_and_drain(
            _act_auto_adopt_plan, [self._plan_candidate()], now=_NOW
        )

        assert recovered == ["GEN-1"]
        assert calls == []
        assert len(approve_calls) == 1
        assert approve_calls[0]["plan_reviewed"] is True
        assert approve_calls[0]["resolved_task"].ticket_id == task.ticket_id
        store = load_dev_queue()
        assert store.tasks[0].stage == Stage.IMPL

    def test_comment_enqueued_after_lock_release(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R5's lock-scope guarantee: the comment enqueue must fire AFTER
        dev_queue_lock() releases, never while held. Prior tests only proved
        *what* gets enqueued; this proves *when* — a regression here would
        silently widen the lock hold to include an outbox store write."""
        from cw import outbox_producer
        from cw.dev_queue import dev_queue_lock as real_lock

        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        events: list[str] = []

        @contextmanager
        def _tracking_lock() -> Iterator[None]:
            with real_lock():
                events.append("locked")
                yield
            events.append("unlocked")

        monkeypatch.setattr("cw.reconcile.gate_recipes.dev_queue_lock", _tracking_lock)

        real_enqueue = outbox_producer.enqueue_prose

        def _tracking_enqueue(*args: Any, **kwargs: Any) -> EnqueueOutcome:
            events.append("comment_enqueued")
            return real_enqueue(*args, **kwargs)

        monkeypatch.setattr(
            "cw.reconcile.gate_recipe_comments.enqueue_prose", _tracking_enqueue
        )

        run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert events == ["locked", "unlocked", "comment_enqueued"]
        assert len(entries_for("acme")) == 1

    def test_comment_skipped_for_dangling_client(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#1279 R7: adopt-plan audit comment is skipped (logged) for a client
        absent from the act phase's populated clients dict — never posted with
        an unscoped cwd. The approve itself still stands."""
        write_clients_yaml(
            ClientSpec("acme", tmp_path, default_branch="main", lanes=_GATE_LANES)
        )
        task = _make_task(stage=Stage.PLAN)  # client="acme"
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        clients_without_acme = {
            "beta": ClientConfig(
                name="beta", workspace_path=tmp_path, default_branch="main"
            )
        }

        deferred = DeferredReconcileJobs()

        with caplog.at_level("WARNING"):
            approved = call_and_drain(
                _act_auto_adopt_plan,
                [self._plan_candidate()],
                now=_NOW,
                clients=clients_without_acme,
                deferred=deferred,
            )

        assert approved == ["GEN-1"]
        assert deferred.post_lock == []
        assert entries_for("acme") == []
        assert any(
            "gate_recipe_comment_skipped" in rec.message for rec in caplog.records
        )


def test_marker_version_fails_closed_when_marker_absent() -> None:
    """_marker_version defends its own fail-closed contract rather than
    depending on callers to pre-check marker presence — direct unit test
    for the branch _clean_plan_snapshot's presence guard never exercises
    (that guard always short-circuits before calling this function)."""
    assert _marker_version("no markers here", marker="<!-- plan-spec-reviewed") is None


def test_plan_spec_marker_matches_gh_marker() -> None:
    """Drift guard for the intentionally-duplicated marker constant: the
    module docstring for _PLAN_SPEC_MARKER says "keep the two in sync" but
    that was previously enforced by comment only. If gh._PLAN_MARKER ever
    changes, this recipe's predicate would silently stop matching (fails
    closed, but silently) — this test converts the comment-only invariant
    into a real assertion."""
    from cw.dev_queue.lifecycle import _PLAN_SPEC_MARKER

    assert _PLAN_SPEC_MARKER == _PLAN_MARKER


def _client_with_lanes(*lanes: LaneConfig) -> ClientConfig:
    return ClientConfig(
        name="acme",
        workspace_path=default_path("ws"),
        default_branch="main",
        lanes=list(lanes),
    )


class TestResolveGateRecipeEnabled:
    """3-tier precedence for resolve_gate_recipe_enabled (RFC 0009 P4)."""

    def test_tier1_task_override_wins_over_lane_and_default(self) -> None:
        """A ticket-level override beats an enabling lane map (True) and a
        disabling lane map (False), in both directions."""
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: True},
                )
            )
        }
        task_off = _make_task(gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: False})
        assert (
            resolve_gate_recipe_enabled(task_off, clients, RECIPE_AUTO_APPROVE_REVIEW)
            is False
        )
        clients_off = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: False},
                )
            )
        }
        task_on = _make_task(gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: True})
        assert (
            resolve_gate_recipe_enabled(
                task_on, clients_off, RECIPE_AUTO_APPROVE_REVIEW
            )
            is True
        )

    def test_tier2_lane_map_wins_over_default(self) -> None:
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: True},
                )
            )
        }
        task = _make_task()
        assert (
            resolve_gate_recipe_enabled(task, clients, RECIPE_AUTO_APPROVE_REVIEW)
            is True
        )

    def test_tier2_lane_map_recipe_miss_falls_through_to_default(self) -> None:
        """A lane map that disables one recipe leaves the other on its
        hardcoded default (on), not implicitly disabled with it."""
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: False},
                )
            )
        }
        task = _make_task()
        assert (
            resolve_gate_recipe_enabled(task, clients, RECIPE_AUTO_APPROVE_REVIEW)
            is False
        )
        assert (
            resolve_gate_recipe_enabled(task, clients, RECIPE_AUTO_ADOPT_PLAN) is True
        )

    def test_tier3_default_on_when_nothing_configured(self) -> None:
        """Size alone never pages the operator: both recipes default on."""
        clients = {"acme": _client_with_lanes(LaneConfig(name="default"))}
        task = _make_task()
        assert (
            resolve_gate_recipe_enabled(task, clients, RECIPE_AUTO_APPROVE_REVIEW)
            is True
        )
        assert (
            resolve_gate_recipe_enabled(task, clients, RECIPE_AUTO_ADOPT_PLAN) is True
        )

    def test_unknown_recipe_name_falls_through_to_off(self) -> None:
        clients = {"acme": _client_with_lanes(LaneConfig(name="default"))}
        assert (
            resolve_gate_recipe_enabled(_make_task(), clients, "no_such_recipe")
            is False
        )

    def test_client_absent_falls_through_to_default(self) -> None:
        task = _make_task(client="ghost")
        assert resolve_gate_recipe_enabled(task, {}, RECIPE_AUTO_APPROVE_REVIEW) is True

    def test_lane_absent_from_client_falls_through_to_default(self) -> None:
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: False},
                )
            )
        }
        task = _make_task(lane="nonexistent")
        assert (
            resolve_gate_recipe_enabled(task, clients, RECIPE_AUTO_APPROVE_REVIEW)
            is True
        )


class TestMasterSwitchVsLane:
    """Master switch on; per-lane enablement decides which rows fire."""

    def test_only_enabled_lane_row_is_a_candidate(self) -> None:
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: False},
                ),
                LaneConfig(
                    name="fastlane",
                    gate_recipes={RECIPE_AUTO_APPROVE_REVIEW: True},
                ),
            )
        }
        task_off = _make_task(ticket_id="GEN-A", lane="default", session_id="sess-a")
        task_on = _make_task(ticket_id="GEN-B", lane="fastlane", session_id="sess-b")
        state = CwState(
            sessions=[
                _make_session(
                    ticket_id="GEN-A",
                    session_id="sess-a",
                    last_result=_clean_result(),
                ),
                _make_session(
                    ticket_id="GEN-B",
                    session_id="sess-b",
                    last_result=_clean_result(),
                ),
            ]
        )

        candidates = _detect_auto_approve_review(
            state, [task_off, task_on], clients=clients, config=_config()
        )

        assert [c.ticket_id for c in candidates] == ["GEN-B"]

    def test_adopt_plan_lane_disabled_yields_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A clean-plan row on a lane that disables auto_adopt_clean_plan is
        gated out even though the plan predicate holds."""
        stub_fetch_plan(monkeypatch, plan_body())
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default",
                    gate_recipes={RECIPE_AUTO_ADOPT_PLAN: False},
                )
            )
        }
        task = _make_task(stage=Stage.PLAN)
        state = CwState(sessions=[_make_session(last_result=_plan_result())])

        candidates = detect_adopt_plan_prefetched(
            state, [task], clients=clients, config=_config()
        )

        assert candidates == []


class TestGateRecipesValidator:
    """Both LaneConfig.gate_recipes and TicketTask.gate_recipes reject
    unrecognized recipe keys at construction (fail-loud)."""

    def test_lane_config_rejects_unrecognized_key(self) -> None:
        with pytest.raises(ValidationError):
            LaneConfig(name="default", gate_recipes={"bogus_recipe": True})

    def test_ticket_task_rejects_unrecognized_key(self) -> None:
        with pytest.raises(ValidationError):
            _make_task(gate_recipes={"bogus_recipe": True})

    def test_lane_config_accepts_recognized_keys(self) -> None:
        lane = LaneConfig(
            name="default",
            gate_recipes={
                RECIPE_AUTO_APPROVE_REVIEW: True,
                RECIPE_AUTO_ADOPT_PLAN: False,
            },
        )
        assert lane.gate_recipes == {
            RECIPE_AUTO_APPROVE_REVIEW: True,
            RECIPE_AUTO_ADOPT_PLAN: False,
        }

    def test_ticket_task_accepts_recognized_keys(self) -> None:
        task = _make_task(
            gate_recipes={
                RECIPE_AUTO_APPROVE_REVIEW: False,
                RECIPE_AUTO_ADOPT_PLAN: True,
            }
        )
        assert task.gate_recipes == {
            RECIPE_AUTO_APPROVE_REVIEW: False,
            RECIPE_AUTO_ADOPT_PLAN: True,
        }

    def test_explicit_none_passes_validator_on_both_models(self) -> None:
        """An explicit None (not just the default) short-circuits both
        gate_recipes field validators without raising."""
        assert LaneConfig(name="default", gate_recipes=None).gate_recipes is None
        assert _make_task(gate_recipes=None).gate_recipes is None


# ---------------------------------------------------------------------------
# auto_adopt_clean_plan on a non-GitHub tracker (the #1906 follow-up): the
# plan-of-record read skips the GitHub-only fetch and resolves the real
# branch-derived worktree for rows whose worktree_path is never stamped.
# ---------------------------------------------------------------------------


def _linear_clients(ws: Path) -> dict[str, ClientConfig]:
    """`_seam1_clients` shape, but rooted at a real tmp workspace that carries
    a ``tracking.primary.system: linear`` project config."""
    from tests._shared.cli_preflight import _write_project_config_yaml

    ws.mkdir(parents=True, exist_ok=True)
    _write_project_config_yaml(ws, "tracking:\n  primary:\n    system: linear\n")
    both_on = {RECIPE_AUTO_APPROVE_REVIEW: True, RECIPE_AUTO_ADOPT_PLAN: True}
    return {
        "acme": ClientConfig(
            name="acme",
            workspace_path=ws,
            default_branch="main",
            lanes=[LaneConfig(name="default", gate_recipes=dict(both_on))],
        )
    }


def _fetch_must_not_run(_ticket_id: str, **_k: Any) -> str | None:
    msg = "fetch_approved_plan_comment must not be called for a linear tracker"
    raise AssertionError(msg)


class TestDetectAdoptPlanTrackerAware:
    def test_linear_tracker_reads_branch_worktree_without_gh(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Linear client, reviewed plan.md in the branch-derived worktree,
        worktree_path=None on the row (the dispatch-driven shape): the
        recipe fires from the local file and never shells out to gh."""
        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment",
            _fetch_must_not_run,
        )
        wt = tmp_path / "wt"
        (wt / ".cw").mkdir(parents=True)
        (wt / ".cw" / "plan.md").write_text(plan_body(), encoding="utf-8")
        patch_worktree(monkeypatch, "worktree_path_for", lambda _c, _b: wt)
        patch_worktree(monkeypatch, "read_branch", lambda _wt: "dev/GEN-1")
        task = _make_task(stage=Stage.PLAN, worktree_path=None)
        state = CwState(sessions=[_make_session(last_result=_plan_result())])

        candidates = detect_adopt_plan_prefetched(
            state, [task], clients=_linear_clients(tmp_path / "ws"), config=_config()
        )

        assert len(candidates) == 1
        assert candidates[0].evidence == _PLAN_SNAPSHOT

    def test_linear_tracker_no_worktree_releases_unreviewed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No local plan and no GitHub to ask: the plan reads as unreviewed
        (released back to PLAN for its full review), and gh is untouched."""
        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment",
            _fetch_must_not_run,
        )
        patch_worktree(
            monkeypatch,
            "worktree_path_for",
            lambda _c, _b: tmp_path / "missing",
        )
        task = _make_task(stage=Stage.PLAN, worktree_path=None)
        state = CwState(sessions=[_make_session(last_result=_plan_result())])

        _assert_released_unreviewed(
            detect_adopt_plan_prefetched(
                state,
                [task],
                clients=_linear_clients(tmp_path / "ws"),
                config=_config(),
            )
        )

    def test_dangling_client_keeps_github_first_behavior(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A row whose client is absent from the clients dict resolves no
        tracker, so the pre-existing GitHub-first fetch still runs."""
        calls: list[str] = []

        def _fetch(ticket_id: str, **_k: Any) -> str | None:
            calls.append(ticket_id)
            return None

        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment", _fetch
        )
        task = _make_task(stage=Stage.PLAN, worktree_path=None)
        state = CwState(sessions=[_make_session(last_result=_plan_result())])

        detect_adopt_plan_prefetched(state, [task], clients={}, config=_config())

        assert calls == ["GEN-1"]


_CLAUDE_NATIVE = "claude-native"


def _plan_backend_extra(backend: str) -> dict[str, object]:
    """The client extra putting the PLAN lane on *backend* (claude-native: default)."""
    if backend == _CLAUDE_NATIVE:
        return {}
    return {"pipeline": {"executors": {"plan": {"backend": backend}}}}


def _ledger_client_yaml(tmp_path: Path, *, backend: str) -> None:
    write_clients_yaml(
        ClientSpec(
            "acme",
            tmp_path,
            default_branch="main",
            lanes=_GATE_LANES,
            extra=_plan_backend_extra(backend),
        )
    )


def _pending_ledger_digest() -> str:
    from cw.plan_ledger import write_ledger
    from tests._shared.plan_ledger_builders import make_ledger as _ledger
    from tests._shared.plan_ledger_builders import make_ledger_finding as _record

    return write_ledger(
        _ledger(
            _record(original_severity="MUST_FIX", effective_severity="MUST_FIX"),
            ticket_id="GEN-1",
        )
    )


def _ledger_clients(*, backend: str) -> dict[str, ClientConfig]:
    from cw.models import StageExecutorConfig

    executors = (
        {}
        if backend == _CLAUDE_NATIVE
        else {Stage.PLAN: StageExecutorConfig(backend=backend)}
    )
    return {
        "acme": _SEAM1_CLIENTS["acme"].model_copy(
            update={"pipeline": StagePipelineConfig(executors=executors)}
        )
    }


class TestAdoptPlanLedger:
    @pytest.mark.parametrize("backend", ["codex", _CLAUDE_NATIVE])
    def test_adopt_requeues_plan_when_the_ledger_is_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        backend: str,
    ) -> None:
        from cw.events import read_events

        _ledger_client_yaml(tmp_path, backend=backend)
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == ["GEN-1"]
        released = load_dev_queue().tasks[0]
        assert (released.status, released.stage) == (
            QueueItemStatus.PENDING,
            Stage.PLAN,
        )
        (event,) = read_events(
            consumer="test-adopt-ledger-pending",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        snapshot = event.payload["predicate_snapshot"]
        assert snapshot["plan_ledger_pending"] is True
        assert snapshot["plan_reviewed"] is True

    def test_a_clean_ledger_row_snapshot_carries_no_ledger_key(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.events import read_events

        _ledger_client_yaml(tmp_path, backend="codex")
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        run_gate_recipes_prefetched(now=_NOW, config=_config())

        (event,) = read_events(
            consumer="test-adopt-ledger-clean",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        assert event.payload["predicate_snapshot"] == _PLAN_SNAPSHOT
        assert load_dev_queue().tasks[0].stage == Stage.IMPL

    def test_adopt_skips_a_reviewed_row_whose_lane_cannot_clear_the_ledger(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.events import read_events

        _ledger_client_yaml(tmp_path, backend="opencode")
        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        with caplog.at_level("WARNING"):
            recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == []
        row = load_dev_queue().tasks[0]
        assert (row.status, row.stage) == (QueueItemStatus.BLOCKED_ON_USER, Stage.PLAN)
        assert row.gate_recipe_failed_at is None
        assert (
            read_events(
                consumer="test-adopt-ledger-stranded",
                event_types=[
                    OrchestratorEventType.GATE_AUTO_APPROVED,
                    OrchestratorEventType.GATE_AUTO_APPROVE_FAILED,
                ],
            )
            == []
        )
        assert entries_for("acme") == []
        assert any(
            "gate_recipe_plan_ledger_stranded" in r.getMessage()
            and "GEN-1" in r.getMessage()
            and "acme" in r.getMessage()
            for r in caplog.records
        )

    def test_an_unreviewed_row_on_an_opencode_lane_still_requeues(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _ledger_client_yaml(tmp_path, backend="opencode")
        stub_fetch_plan(monkeypatch, None)
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))

        recovered = run_gate_recipes_prefetched(now=_NOW, config=_config())

        assert recovered == ["GEN-1"]
        assert load_dev_queue().tasks[0].status == QueueItemStatus.PENDING

    def test_act_without_clients_still_marks_a_pending_ledger(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.events import read_events

        _ledger_client_yaml(tmp_path, backend="codex")
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        save_dev_queue(DevQueueStore(tasks=[task]))
        save_state(CwState(sessions=[_make_session(last_result=_plan_result())]))
        candidate = GateRecipeCandidate(
            ticket_id="GEN-1",
            client="acme",
            lane="default",
            recipe=RECIPE_AUTO_ADOPT_PLAN,
            evidence=dict(_PLAN_SNAPSHOT),
            session_id="sess-1",
        )

        assert call_and_drain(_act_auto_adopt_plan, [candidate], now=_NOW) == ["GEN-1"]

        (event,) = read_events(
            consumer="test-adopt-ledger-no-clients",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVED],
        )
        assert event.payload["predicate_snapshot"]["plan_ledger_pending"] is True

    def test_will_release_is_false_for_a_stranded_ledger_row(self) -> None:
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        assert not gate_recipe_will_release(
            task, _plan_result(), _ledger_clients(backend="opencode"), _config()
        )

    @pytest.mark.parametrize("backend", ["codex", _CLAUDE_NATIVE])
    def test_will_release_is_true_for_a_ledger_row_on_a_ledger_lane(
        self, backend: str
    ) -> None:
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        assert gate_recipe_will_release(
            task, _plan_result(), _ledger_clients(backend=backend), _config()
        )

    def test_will_release_is_false_for_a_ledger_row_with_an_unknown_client(
        self,
    ) -> None:
        task = _make_task(stage=Stage.PLAN, plan_ledger_digest=_pending_ledger_digest())
        assert not gate_recipe_will_release(task, _plan_result(), {}, _config())

    def test_will_release_is_true_for_a_row_with_no_ledger(self) -> None:
        assert gate_recipe_will_release(
            _make_task(stage=Stage.PLAN),
            _plan_result(),
            _ledger_clients(backend=_CLAUDE_NATIVE),
            _config(),
        )


class TestImplStop:
    """#4420: the plan recipe never releases an operator stop before impl."""

    @staticmethod
    def _stopped() -> dict[str, ClientConfig]:
        client = _SEAM1_CLIENTS["acme"].model_copy(update={"impl_gate": "manual"})
        return {"acme": client}

    def test_a_stopped_plan_park_is_not_released(self) -> None:
        task = _make_task(stage=Stage.PLAN)
        args = (task, _plan_result())
        assert gate_recipe_will_release(*args, _SEAM1_CLIENTS, _config())
        assert not gate_recipe_will_release(*args, self._stopped(), _config())

    def test_detect_skips_a_stopped_row(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment",
            forbidden_plan_fetch(),
        )
        state = CwState(sessions=[_make_session(last_result=_plan_result())])
        candidates = detect_adopt_plan_prefetched(
            state,
            [_make_task(stage=Stage.PLAN)],
            clients=self._stopped(),
            config=_config(),
        )
        assert candidates == []

    @staticmethod
    def _without_impl(*stages: Stage) -> dict[str, ClientConfig]:
        client = _SEAM1_CLIENTS["acme"].model_copy(
            update={
                "review_gate": "manual",
                "pipeline": StagePipelineConfig(stages=list(stages)),
            }
        )
        return {"acme": client}

    def test_a_review_stop_on_a_pipeline_without_impl_holds_the_plan_park(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "cw.reconcile.gate_recipes.fetch_approved_plan_comment",
            forbidden_plan_fetch(),
        )
        clients = self._without_impl(Stage.PLAN, Stage.REVIEW, Stage.FINALIZE)
        task = _make_task(stage=Stage.PLAN)
        state = CwState(sessions=[_make_session(last_result=_plan_result())])

        assert not gate_recipe_will_release(task, _plan_result(), clients, _config())
        assert (
            detect_adopt_plan_prefetched(
                state, [task], clients=clients, config=_config()
            )
            == []
        )

    @pytest.mark.parametrize("stages", [(Stage.PLAN,), (Stage.REVIEW, Stage.FINALIZE)])
    def test_a_row_with_no_next_stage_does_not_raise(
        self, stages: tuple[Stage, ...]
    ) -> None:
        task = _make_task(stage=Stage.PLAN)
        clients = self._without_impl(*stages)

        assert gate_recipe_will_release(task, _plan_result(), clients, _config())

    def test_a_stop_added_after_detect_emits_the_held_correction(
        self, tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.events import read_events

        stub_fetch_plan(monkeypatch, plan_body())
        task = _make_task(stage=Stage.PLAN)
        save_dev_queue(DevQueueStore(tasks=[task]))
        state = CwState(sessions=[_make_session(last_result=_plan_result())])
        save_state(state)
        candidates = detect_adopt_plan_prefetched(
            state, [task], clients=_SEAM1_CLIENTS, config=_config()
        )
        assert len(candidates) == 1
        before = load_dev_queue()
        # The operator adds the stop inside the detect-to-act window.
        write_clients_yaml(
            ClientSpec(
                "acme",
                tmp_path,
                default_branch="main",
                lanes=_GATE_LANES,
                extra={"impl_gate": "manual"},
            )
        )

        recovered = call_and_drain(_act_auto_adopt_plan, candidates, now=_NOW)

        assert recovered == []
        assert load_dev_queue() == before
        assert before.tasks[0].gate_recipe_failed_at is None
        assert entries_for("acme") == []
        (held,) = read_events(
            consumer="test-impl-stop-held",
            event_types=[OrchestratorEventType.GATE_AUTO_APPROVE_HELD],
        )
        assert held.correlation_id == "GEN-1"
        assert held.payload == {
            "ticket_id": "GEN-1",
            "client": "acme",
            "lane": "default",
            "session_id": "sess-1",
            "recipe": RECIPE_AUTO_ADOPT_PLAN,
        }
