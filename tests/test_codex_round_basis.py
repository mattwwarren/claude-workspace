"""The codex loop records its review basis on every built-in loop round (#4114).

``cw.codex_round_basis.derive_codex_round_basis`` runs at the two places a codex
loop round is recorded: ``LoopRoundRecorder._compute_round`` (each dirty pass)
and ``cw.codex_clean_ledger._record_loop_round`` (the final clean pass). This
is recording only: the tests pin what lands on the ledger, not what a pass
reads. Git is real throughout, so every basis is derived against real shas.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

import cw.review_convergence._basis as basis_module
from cw._git import is_ancestor
from cw._lock_guard import held_locks
from cw.codex_clean_confirm import apply_clean_confirm
from cw.codex_fix_loop import run_review_with_fix_loop
from cw.models.engine_round import BasisFullReason, EngineRoundBasis
from cw.review_convergence import (
    LEDGER_STATUS_CONVERGED,
    round_prior_head,
    round_read_mode,
)
from tests._claude_review_helpers import RoleAwareClaudeRunner
from tests._codex_review_helpers import _task
from tests._review_convergence_helpers import (
    consolidated_verdict,
    dirty_confirm_ledger,
    live_merge_base,
    merge_origin_commit,
)
from tests._shared.git_repos import git_in
from tests.test_codex_background import _clean_result
from tests.test_codex_clean_confirm import _clean_role
from tests.test_codex_fix_loop import (
    _MF_DOC,
    _editor,
    _FixLoopRunner,
    _worktree,
)
from tests.test_codex_loop_rounds import (
    _TICKET,
    _advance,
    _af,
    _client,
    _cycle,
    _engine_cycle,
    _exclude_cw,
    _head,
    _ledger,
    _no_claude,
    _recorder,
)
from tests.test_review_convergence import _sharded
from tests.test_review_convergence_basis import _full

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.codex_fix_loop.rounds import CycleRound
    from cw.codex_loop_rounds import LoopRoundRecorder
    from cw.review_findings import AcceptedFinding

_SID = "s-basis"
_MAX_CYCLES = 8


@pytest.fixture
def wt(make_git_repo_with_origin: Callable[..., tuple[Path, Path]]) -> Path:
    worktree, _origin = make_git_repo_with_origin("wt-round-basis")
    return _exclude_cw(worktree)


def _rec(worktree: Path) -> LoopRoundRecorder:
    """One recorder: a second one would reconcile (and may reset) the ledger."""
    return _recorder(worktree, client=_client(worktree, max_cycles=_MAX_CYCLES))


def _rereview_cycle(
    cycle: int, previous: str | None, sha: str, *accepted: AcceptedFinding
) -> CycleRound:
    """A cycle whose verdict carries *previous* as its re-review baseline."""
    base = _cycle(cycle, sha, *accepted)
    verdict = base.verdict.model_copy(update={"previous_reviewed_sha": previous})
    return base._replace(verdict=verdict)


def _bases(worktree: Path) -> list[EngineRoundBasis | None]:
    return [record.basis for record in _ledger(worktree).rounds]


def _delta(prior_head: str, prior_round: int, diff_base: str) -> EngineRoundBasis:
    return EngineRoundBasis(
        mode="delta",
        prior_head=prior_head,
        prior_round=prior_round,
        diff_base=diff_base,
    )


# --- recorder path --------------------------------------------------------------


def test_cycle0_on_a_fresh_ledger_is_full_first_round(wt: Path) -> None:
    stop = _rec(wt).record(_cycle(0, _head(wt), _af("Bug A")))

    assert stop is None
    assert _bases(wt) == [_full(BasisFullReason.FIRST_ROUND, live_merge_base(wt))]


def test_rereview_after_a_fix_commit_records_delta_with_the_prior_head(
    wt: Path,
) -> None:
    recorder = _rec(wt)
    s0 = _head(wt)
    recorder.record(_cycle(0, s0, _af("Bug A")))
    s1 = _advance(wt, "c1.py")

    stop = recorder.record(_rereview_cycle(1, s0, s1, _af("Bug B")))

    assert stop is None
    ledger = _ledger(wt)
    assert ledger.rounds[1].basis == _delta(s0, 1, live_merge_base(wt))
    assert round_read_mode(ledger.rounds[1]) == "delta"
    assert round_prior_head(ledger.rounds[1]) == s0


def test_a_no_commit_fix_cycle_records_delta_at_the_same_head(wt: Path) -> None:
    recorder = _rec(wt)
    s0 = _head(wt)
    recorder.record(_cycle(0, s0, _af("Bug A")))

    recorder.record(_rereview_cycle(1, s0, s0, _af("Bug B")))

    second = _ledger(wt).rounds[1]
    assert second.basis == _delta(s0, 1, live_merge_base(wt))
    assert second.reviewed_sha == s0


def test_a_rewritten_prior_head_records_full_not_ancestor(wt: Path) -> None:
    recorder = _rec(wt)
    s0 = _head(wt)
    recorder.record(_cycle(0, s0, _af("Bug A")))
    git_in(wt, "reset", "--hard", "HEAD~1")
    s1 = _advance(wt, "rewritten.py")
    assert s1 != s0

    recorder.record(_rereview_cycle(1, s0, s1, _af("Bug B")))

    assert _bases(wt)[1] == _full(
        BasisFullReason.PRIOR_HEAD_NOT_ANCESTOR, live_merge_base(wt)
    )


def test_a_real_default_merge_records_base_changed_then_delta(
    wt: Path, tmp_path: Path
) -> None:
    recorder = _rec(wt)
    s0 = _head(wt)
    recorder.record(_cycle(0, s0, _af("Bug A")))
    merge_origin_commit(wt, tmp_path / "side", "main", "main_only.py")
    merged = _head(wt)
    new_base = live_merge_base(wt)
    assert new_base != _ledger(wt).diff_base

    recorder.record(_rereview_cycle(1, s0, merged, _af("Bug B")))
    s2 = _advance(wt, "c2.py")
    recorder.record(_rereview_cycle(2, merged, s2, _af("Bug C")))

    # The round stores the post-pin base: derived before the pin it would be
    # a delta against the old base.
    assert _bases(wt)[1:] == [
        _full(BasisFullReason.BASE_CHANGED, new_base),
        _delta(merged, 2, new_base),
    ]


def test_an_incomplete_prior_round_records_full_prior_round_incomplete(
    wt: Path,
) -> None:
    recorder = _rec(wt)
    s0 = _head(wt)
    first = _cycle(0, s0, _af("Bug A"))
    recorder.record(first._replace(verdict=_sharded(first.verdict, True, False, True)))
    s1 = _advance(wt, "c1.py")

    recorder.record(_rereview_cycle(1, s0, s1, _af("Bug B")))

    assert _ledger(wt).rounds[0].unread is True
    assert _bases(wt)[1] == _full(
        BasisFullReason.PRIOR_ROUND_INCOMPLETE, live_merge_base(wt)
    )


@pytest.mark.parametrize("has_prior_round", [True, False])
def test_a_baseline_that_is_not_the_ledgers_prior_head_records_mismatch(
    wt: Path, has_prior_round: bool
) -> None:
    recorder = _rec(wt)
    s0 = _head(wt)
    if has_prior_round:
        recorder.record(_cycle(0, s0, _af("Bug A")))
        s1 = _advance(wt, "c1.py")
        s2 = _advance(wt, "c2.py")
        pass_ = _rereview_cycle(1, s1, s2, _af("Bug B"))
        index = 1
    else:
        pass_ = _rereview_cycle(0, s0, s0, _af("Bug A"))
        index = 0

    recorder.record(pass_)

    assert _bases(wt)[index] == _full(
        BasisFullReason.LOOP_BASELINE_MISMATCH, live_merge_base(wt)
    )


def test_cycle0_after_a_dirty_confirm_is_loop_reentry_then_delta(wt: Path) -> None:
    s0 = _head(wt)
    dirty_confirm_ledger(
        wt,
        consolidated_verdict(accepted=[("MUST_FIX", "confirm bug")]),
        ticket_id=_TICKET,
    )
    recorder = _rec(wt)

    recorder.record(_cycle(0, s0, _af("Own bug")))
    s1 = _advance(wt, "c1.py")
    recorder.record(_rereview_cycle(1, s0, s1, _af("Next bug")))

    base = live_merge_base(wt)
    assert _bases(wt)[2:] == [
        _full(BasisFullReason.LOOP_REENTRY, base),
        _delta(s0, 3, base),
    ]


def test_a_legacy_ledger_records_base_changed_once_then_delta(wt: Path) -> None:
    s0 = _head(wt)
    legacy = dirty_confirm_ledger(
        wt,
        consolidated_verdict(accepted=[("MUST_FIX", "confirm bug")]),
        ticket_id=_TICKET,
    )
    assert all(record.basis is None for record in legacy.rounds)
    seed = _af("Claude seed")
    recorder = _recorder(wt, client=_client(wt, max_cycles=_MAX_CYCLES), seeds=(seed,))

    recorder.record(_cycle(0, s0, seed))
    assert len(_ledger(wt).rounds) == len(legacy.rounds)
    s1 = _advance(wt, "c1.py")
    recorder.record(_rereview_cycle(1, s0, s1, _af("Bug B")))
    s2 = _advance(wt, "c2.py")
    recorder.record(_rereview_cycle(2, s1, s2, _af("Bug C")))

    base = live_merge_base(wt)
    assert _bases(wt)[2:] == [
        _full(BasisFullReason.BASE_CHANGED, base),
        _delta(s1, 3, base),
    ]


def test_an_engine_round_stores_no_basis(wt: Path) -> None:
    stop = _rec(wt).record(_engine_cycle(_head(wt), _af("Engine bug")))

    assert stop is None
    (record,) = _ledger(wt).rounds
    assert record.engine is True
    assert record.basis is None


def test_ancestry_runs_with_no_lock_held(
    wt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0019: the git ancestry check never runs under a ledger lock."""
    real = is_ancestor
    held_at_call: list[tuple[object, ...]] = []

    def _spy(worktree: Path, ancestor: str, descendant: str) -> bool | None:
        held_at_call.append(held_locks())
        return real(worktree, ancestor, descendant)

    monkeypatch.setattr(basis_module, "is_ancestor", _spy)
    recorder = _rec(wt)
    s0 = _head(wt)
    recorder.record(_cycle(0, s0, _af("Bug A")))
    s1 = _advance(wt, "c1.py")

    recorder.record(_rereview_cycle(1, s0, s1, _af("Bug B")))

    assert held_at_call == [()]


# --- gate path ------------------------------------------------------------------


def test_the_final_clean_round_records_delta_and_the_confirm_records_none(
    wt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")
    s0 = _head(wt)
    _rec(wt).record(_cycle(0, s0, _af("Bug A")))
    s1 = _advance(wt, "c1.py")
    result, verdict = _clean_result(wt, _TICKET, sha=s1)
    verdict = verdict.model_copy(update={"previous_reviewed_sha": s0})

    apply_clean_confirm(
        task=_task(),
        worktree=wt,
        client=_client(wt),
        sid=_SID,
        runner=RoleAwareClaudeRunner(_clean_role),
        deadline=None,
        result=result,
        verdict=verdict,
    )

    ledger = _ledger(wt)
    assert [r.kind for r in ledger.rounds] == ["loop", "loop", "confirm"]
    assert ledger.rounds[1].basis == _delta(s0, 1, live_merge_base(wt))
    assert ledger.rounds[2].basis is None
    assert ledger.status == LEDGER_STATUS_CONVERGED


@pytest.mark.parametrize(
    ("after_dirty_confirm", "reason"),
    [
        (False, "first_round"),
        (True, "loop_reentry"),
    ],
)
def test_a_clean_cycle0_through_the_gate_is_full(
    wt: Path,
    monkeypatch: pytest.MonkeyPatch,
    after_dirty_confirm: bool,
    reason: str,
) -> None:
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: None)
    rounds_before = 0
    if after_dirty_confirm:
        seeded = dirty_confirm_ledger(
            wt,
            consolidated_verdict(accepted=[("MUST_FIX", "confirm bug")]),
            ticket_id=_TICKET,
        )
        rounds_before = len(seeded.rounds)
    result, verdict = _clean_result(wt, _TICKET, sha=_head(wt))

    apply_clean_confirm(
        task=_task(),
        worktree=wt,
        client=_client(wt),
        sid=_SID,
        runner=RoleAwareClaudeRunner(_no_claude),
        deadline=None,
        result=result,
        verdict=verdict,
    )

    recorded = _ledger(wt).rounds[rounds_before]
    assert recorded.kind == "loop"
    assert recorded.basis == _full(BasisFullReason(reason), live_merge_base(wt))


# --- real driver ----------------------------------------------------------------


def test_the_real_loop_records_full_then_delta(
    make_git_repo: Callable[..., Path],
) -> None:
    """The real ``_rereview`` supplies the baseline; a scripted one does not."""
    worktree = _exclude_cw(_worktree(make_git_repo, "wt-basis-driver"))
    cycle0_head = _head(worktree)
    runner = _FixLoopRunner([_MF_DOC, _MF_DOC], fix_behaviors=[_editor()])

    run_review_with_fix_loop(
        runner=runner,
        task=_task(),
        worktree=worktree,
        default_branch="main",
        base_branch="main",
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=None,
        session_id="s-basis-driver",
        fix_loop_enabled=True,
        cycle_observer=_recorder(worktree),
    )

    ledger = _ledger(worktree)
    assert ledger.diff_base is not None
    first, second = (record.basis for record in ledger.rounds)
    assert first == _full(BasisFullReason.FIRST_ROUND, ledger.diff_base)
    assert second == _delta(cycle0_head, 1, ledger.diff_base)
