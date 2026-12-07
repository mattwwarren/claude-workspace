"""Unit tests for the built-in round basis (#4112, RFC 0022 R1).

``cw.review_convergence._basis`` derives the review basis (full or delta) from
the ledger and HEAD. Git is real where ancestry matters: the commits come from
``make_git_repo`` and the engine records rounds against their real shas.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.models.engine_round import BasisFullReason, EngineRoundBasis, EngineRoundRecord
from cw.review_convergence import ConvergenceLedger, RoundRecord
from cw.review_convergence._basis import (
    LedgerRead,
    derive_round_basis,
    read_ledger_for_basis,
    round_prior_head,
    round_read_mode,
    verify_round_basis,
)
from cw.review_convergence._models import ConvergenceError, StopRelease, UnreadFindings
from tests._review_convergence_helpers import (
    fresh_ledger,
    ledger_with_rounds,
    old_ledger_json,
    real_fix,
    record,
    write_ledger,
)
from tests._shared.git_repos import commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

SHA_A = "a" * 40
SHA_B = "b" * 40
_BASIS_MODULE = "cw.review_convergence._basis"


@pytest.fixture
def repo(make_git_repo: Callable[..., Path], tmp_path: Path) -> Path:
    return make_git_repo(tmp_path / "wt")


def _commit(repo: Path, name: str) -> str:
    commit_tracked_file(repo, f"{name}.py", f"x = '{name}'\n")
    return git_in(repo, "rev-parse", "HEAD")


def _derive(
    ledger: ConvergenceLedger | None, repo: Path, head: str
) -> EngineRoundBasis:
    read = LedgerRead(ledger, None)
    if ledger is None:
        read = LedgerRead(None, BasisFullReason.MISSING_LEDGER)
    return derive_round_basis(read, worktree=repo, head=head).basis


def _full(reason: BasisFullReason, diff_base: str | None = None) -> EngineRoundBasis:
    return EngineRoundBasis(mode="full", full_reason=reason.value, diff_base=diff_base)


def _round_with(**update: object) -> RoundRecord:
    """A real recorded round, with *update* applied to the frozen record."""
    ledger, _ = record(fresh_ledger(), sha=SHA_A)
    return ledger.rounds[0].model_copy(update=update)


def _engine_record(basis: EngineRoundBasis) -> EngineRoundRecord:
    return EngineRoundRecord(
        basis=basis,
        diff_base=SHA_B,
        skill="skill",
        skill_tree="tree",
        acceptance_ids=[],
        findings=[],
    )


# --- enum pin -----------------------------------------------------------------


def test_basis_full_reason_values_are_the_r6_list() -> None:
    assert {r.value for r in BasisFullReason} == {
        "first_round",
        "ledger_reset",
        "missing_ledger",
        "ledger_unreadable",
        "prior_round_incomplete",
        "prior_head_not_ancestor",
        "prior_head_unverifiable",
        "same_head",
        "base_changed",
        "backend_changed",
        "engine_changed",
        "not_a_loop_round",
        "loop_reentry",
        "loop_baseline_mismatch",
    }


# --- rules 1 and 2: ledger readability ------------------------------------------


def test_rule1_absent_ledger_is_missing_ledger(tmp_path: Path) -> None:
    read = read_ledger_for_basis(tmp_path / "nope.json")
    assert read == (None, BasisFullReason.MISSING_LEDGER)


def test_rule2_corrupt_json_is_ledger_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    path.write_text("{not json", encoding="utf-8")
    assert read_ledger_for_basis(path).failure is BasisFullReason.LEDGER_UNREADABLE


def test_rule2_directory_path_is_ledger_unreadable(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    path.mkdir()
    assert read_ledger_for_basis(path).failure is BasisFullReason.LEDGER_UNREADABLE


def test_readable_ledger_has_no_failure(tmp_path: Path) -> None:
    path = write_ledger(tmp_path, fresh_ledger())
    read = read_ledger_for_basis(path)
    assert read.failure is None
    assert read.ledger is not None


def test_missing_and_unreadable_ledgers_report_no_next_action(
    repo: Path, tmp_path: Path
) -> None:
    missing = derive_round_basis(
        LedgerRead(None, BasisFullReason.MISSING_LEDGER), worktree=repo, head=SHA_A
    )
    assert missing.basis == _full(BasisFullReason.MISSING_LEDGER)
    assert missing.next_action is None


# --- rules 3 to 10: full reasons --------------------------------------------------


def test_rule4_empty_ledger_is_first_round(repo: Path) -> None:
    head = _commit(repo, "one")
    assert _derive(fresh_ledger(), repo, head) == _full(BasisFullReason.FIRST_ROUND)


def test_rule4_rounds_before_epoch_start_are_ledger_reset(repo: Path) -> None:
    head = _commit(repo, "one")
    ledger = ledger_with_rounds([real_fix()], shas=[SHA_A])
    ledger = ledger.model_copy(update={"epoch_start_round": 1})
    assert _derive(ledger, repo, head) == _full(BasisFullReason.LEDGER_RESET)


@pytest.mark.parametrize(
    "status",
    ["fix", "confirm", "done", "stopped"],
)
def test_rule3_not_a_loop_round(repo: Path, status: str) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(fresh_ledger(), real_fix(), sha=first)
    if status == "fix":
        basis = _derive(ledger, repo, first)
    else:
        changed = {
            "confirm": {"status": "awaiting_confirm", "awaiting_confirm_sha": first},
            "done": {"status": "converged", "last_clean_sha": first},
            "stopped": {"status": "stopped"},
        }[status]
        basis = _derive(ledger.model_copy(update=changed), repo, first)
    assert basis == _full(BasisFullReason.NOT_A_LOOP_ROUND)


def test_rule5_unread_latest_round_is_prior_round_incomplete(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(
        fresh_ledger(),
        real_fix(),
        sha=first,
        unread=UnreadFindings(failed_roles=("reviewer",)),
    )
    head = _commit(repo, "two")
    assert _derive(ledger, repo, head) == _full(BasisFullReason.PRIOR_ROUND_INCOMPLETE)


def test_rule6_backend_change_on_loop_prior(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(fresh_ledger(), real_fix(), sha=first, backend="codex")
    head = _commit(repo, "two")
    assert _derive(ledger, repo, head) == _full(BasisFullReason.BACKEND_CHANGED)


def test_rule7_engine_prior_is_engine_changed(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(fresh_ledger(), real_fix(), sha=first, engine=True)
    head = _commit(repo, "two")
    assert _derive(ledger, repo, head) == _full(BasisFullReason.ENGINE_CHANGED)


def test_rule8_stored_base_differs_is_base_changed(repo: Path) -> None:
    first = _commit(repo, "one")
    stored = _full(BasisFullReason.FIRST_ROUND, diff_base=SHA_A)
    ledger, _ = record(
        fresh_ledger(diff_base=SHA_B), real_fix(), sha=first, basis=stored
    )
    head = _commit(repo, "two")
    assert _derive(ledger, repo, head) == _full(BasisFullReason.BASE_CHANGED, SHA_B)


def test_rule8_no_basis_carrying_round_fails_closed(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(fresh_ledger(), real_fix(), sha=first)
    head = _commit(repo, "two")
    assert _derive(ledger, repo, head) == _full(BasisFullReason.BASE_CHANGED)


def test_rule9_rebased_prior_is_not_ancestor(repo: Path) -> None:
    root = git_in(repo, "rev-parse", "HEAD")
    first = _commit(repo, "one")
    ledger, _ = record(
        fresh_ledger(), real_fix(), sha=first, basis=_full(BasisFullReason.FIRST_ROUND)
    )
    git_in(repo, "reset", "--hard", root)
    head = _commit(repo, "rebased")
    assert _derive(ledger, repo, head) == _full(BasisFullReason.PRIOR_HEAD_NOT_ANCESTOR)


def test_rule9_absent_object_is_unverifiable(repo: Path) -> None:
    head = _commit(repo, "one")
    ledger, _ = record(
        fresh_ledger(), real_fix(), sha=SHA_A, basis=_full(BasisFullReason.FIRST_ROUND)
    )
    assert _derive(ledger, repo, head) == _full(BasisFullReason.PRIOR_HEAD_UNVERIFIABLE)


def test_rule9_non_hex_prior_is_unverifiable_without_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _commit(repo, "one")
    ledger, _ = record(
        fresh_ledger(),
        real_fix(),
        sha="sha-0001",
        basis=_full(BasisFullReason.FIRST_ROUND),
    )

    def _no_git(*_args: object, **_kwargs: object) -> bool:
        msg = "is_ancestor must not run for a non-hex prior sha"
        raise AssertionError(msg)

    monkeypatch.setattr(f"{_BASIS_MODULE}.is_ancestor", _no_git)
    assert _derive(ledger, repo, head) == _full(BasisFullReason.PRIOR_HEAD_UNVERIFIABLE)


def test_rule10_same_head_after_same_tip_release(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(
        fresh_ledger(), real_fix(), sha=first, basis=_full(BasisFullReason.FIRST_ROUND)
    )
    released = ledger.model_copy(
        update={
            "status": "in_progress",
            "releases": [_stop_release(round_number=len(ledger.rounds), sha=first)],
        }
    )
    assert _derive(released, repo, first) == _full(BasisFullReason.SAME_HEAD)


def _stop_release(*, round_number: int, sha: str) -> StopRelease:
    return StopRelease(
        at="2026-12-06T00:00:00Z",
        round=round_number,
        reason="same-tip release",
        cause="new_commits",
        sha=sha,
    )


# --- rule 11: delta --------------------------------------------------------------


def test_rule11_real_commits_give_delta(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(
        fresh_ledger(diff_base=SHA_A),
        real_fix(),
        sha=first,
        basis=_full(BasisFullReason.FIRST_ROUND, diff_base=SHA_A),
    )
    head = _commit(repo, "two")
    basis = _derive(ledger, repo, head)
    assert basis == EngineRoundBasis(
        mode="delta", prior_head=first, prior_round=1, diff_base=SHA_A
    )


def _stored_delta_ledger(first: str) -> ConvergenceLedger:
    """A ledger whose one round echoed a basis carrying the ledger's base."""
    ledger, _ = record(
        fresh_ledger(diff_base=SHA_A),
        real_fix(),
        sha=first,
        basis=_full(BasisFullReason.FIRST_ROUND, diff_base=SHA_A),
    )
    return ledger


def _delta_at(first: str) -> EngineRoundBasis:
    return EngineRoundBasis(
        mode="delta", prior_head=first, prior_round=1, diff_base=SHA_A
    )


def test_after_read_skips_the_due_and_same_head_rules(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger = _stored_delta_ledger(first)

    # A dirty round at the head: next_action is "fix", so the due rule fires.
    read = LedgerRead(ledger, None)
    default = derive_round_basis(read, worktree=repo, head=first).basis
    after = derive_round_basis(read, worktree=repo, head=first, after_read=True).basis
    assert default == _full(BasisFullReason.NOT_A_LOOP_ROUND, SHA_A)
    assert after == _delta_at(first)

    # A same-tip release is "loop_round" again, so same_head fires.
    released = ledger.model_copy(
        update={
            "status": "in_progress",
            "releases": [_stop_release(round_number=len(ledger.rounds), sha=first)],
        }
    )
    read = LedgerRead(released, None)
    default = derive_round_basis(read, worktree=repo, head=first).basis
    after = derive_round_basis(read, worktree=repo, head=first, after_read=True).basis
    assert default == _full(BasisFullReason.SAME_HEAD, SHA_A)
    assert after == _delta_at(first)


def test_after_read_keeps_the_trust_rules(repo: Path) -> None:
    first = _commit(repo, "one")
    ledger, _ = record(fresh_ledger(), real_fix(), sha=first)

    basis = derive_round_basis(
        LedgerRead(ledger, None), worktree=repo, head=first, after_read=True
    ).basis

    assert basis == _full(BasisFullReason.BASE_CHANGED)


def test_full_basis_carries_the_ledger_diff_base(repo: Path) -> None:
    head = _commit(repo, "one")
    basis = _derive(fresh_ledger(diff_base=SHA_A), repo, head)
    assert basis.diff_base == SHA_A


# --- verify_round_basis ---------------------------------------------------------


def test_verify_none_claim_returns_none(repo: Path) -> None:
    head = _commit(repo, "one")
    assert verify_round_basis(None, fresh_ledger(), worktree=repo, head=head) is None


def test_verify_matching_claim_returns_claim(repo: Path) -> None:
    head = _commit(repo, "one")
    ledger = fresh_ledger()
    claim = _derive(ledger, repo, head)
    assert verify_round_basis(claim, ledger, worktree=repo, head=head) == claim


def test_verify_mismatch_raises(repo: Path) -> None:
    head = _commit(repo, "one")
    stale = EngineRoundBasis(mode="delta", prior_head=SHA_A, prior_round=1)
    with pytest.raises(ConvergenceError, match="rerun review"):
        verify_round_basis(stale, fresh_ledger(), worktree=repo, head=head)


def test_echoed_command_output_keys_are_tolerated() -> None:
    echoed = {
        "mode": "full",
        "full_reason": "first_round",
        "prior_head": None,
        "prior_round": None,
        "next_action": "loop_round",
        "head": SHA_A,
    }
    assert EngineRoundBasis.model_validate(echoed) == _full(BasisFullReason.FIRST_ROUND)


# --- accessors ------------------------------------------------------------------


def _delta(prior: str, round_number: int = 1) -> EngineRoundBasis:
    return EngineRoundBasis(mode="delta", prior_head=prior, prior_round=round_number)


@pytest.mark.parametrize(
    ("update", "mode", "prior"),
    [
        ({"basis": _delta(SHA_B)}, "delta", SHA_B),
        ({"basis": _full(BasisFullReason.FIRST_ROUND)}, "full", None),
        (
            {
                "basis": _full(BasisFullReason.FIRST_ROUND),
                "engine_review": _engine_record(_delta(SHA_A)),
            },
            "full",
            None,
        ),
        ({"engine_review": _engine_record(_delta(SHA_A))}, "delta", SHA_A),
        ({"kind": "delta"}, "delta", None),
        ({}, "full", None),
    ],
)
def test_accessors_follow_r3_precedence(
    update: dict[str, object], mode: str, prior: str | None
) -> None:
    round_record = _round_with(**update)
    assert round_read_mode(round_record) == mode
    assert round_prior_head(round_record) == prior


def test_legacy_engine_delta_round_reads_delta() -> None:
    round_record = _round_with(engine=True, engine_review=_engine_record(_delta(SHA_A)))
    assert round_read_mode(round_record) == "delta"


# --- model and _apply_round -------------------------------------------------------


def test_unread_bit_set_on_dirty_round_with_lost_findings() -> None:
    ledger, _ = record(
        fresh_ledger(),
        real_fix(),
        sha=SHA_A,
        unread=UnreadFindings(failed_roles=("reviewer",)),
    )
    assert ledger.rounds[-1].unread is True


def test_unread_bit_false_for_findings_form_and_clean_round() -> None:
    dirty, _ = record(fresh_ledger(), real_fix(), sha=SHA_A)
    clean, _ = record(fresh_ledger(), sha=SHA_A)
    assert dirty.rounds[-1].unread is False
    assert clean.rounds[-1].unread is False


def test_clean_round_with_unread_still_raises() -> None:
    with pytest.raises(ConvergenceError):
        record(
            fresh_ledger(),
            sha=SHA_A,
            unread=UnreadFindings(failed_roles=("reviewer",)),
        )


def test_basis_dropped_on_engine_round() -> None:
    ledger, _ = record(
        fresh_ledger(),
        real_fix(),
        sha=SHA_A,
        basis=_full(BasisFullReason.FIRST_ROUND),
        engine=True,
    )
    assert ledger.rounds[-1].basis is None


def test_basis_kept_on_builtin_loop_round() -> None:
    stored = _full(BasisFullReason.FIRST_ROUND)
    ledger, _ = record(fresh_ledger(), real_fix(), sha=SHA_A, basis=stored)
    assert ledger.rounds[-1].basis == stored


# --- byte-identical dumps -------------------------------------------------------


def test_new_fields_absent_from_dump_when_unset() -> None:
    ledger, _ = record(fresh_ledger(), real_fix(), sha=SHA_A)
    dumped = json.loads(ledger.model_dump_json())
    assert "basis" not in dumped["rounds"][0]
    assert "unread" not in dumped["rounds"][0]
    assert dumped["schema_version"] == 1


def test_legacy_ledger_dump_has_no_new_keys() -> None:
    legacy = json.loads(old_ledger_json())
    dumped = json.loads(ConvergenceLedger.model_validate(legacy).model_dump_json())
    assert "basis" not in dumped["rounds"][0]
    assert "unread" not in dumped["rounds"][0]
    assert dumped["schema_version"] == 1


def test_engine_basis_without_diff_base_dumps_without_the_key() -> None:
    dumped = json.loads(_full(BasisFullReason.FIRST_ROUND).model_dump_json())
    assert "diff_base" not in dumped


def test_ledger_with_rounds_helper_still_records_clean_without_basis() -> None:
    ledger = ledger_with_rounds([real_fix()], shas=[SHA_A])
    assert all(r.basis is None for r in ledger.rounds)
    assert isinstance(ledger.rounds[0], RoundRecord)
