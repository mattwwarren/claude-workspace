"""CLI tests for ``cw review converge basis`` and the record-round echo (#4112).

Git is real: every case is a ``make_git_repo`` worktree with real commits, and
the CLI runs with the worktree as cwd, which is where ``record-round`` resolves
its ``--ledger`` and where the basis command reads HEAD.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.models.engine_round import BasisFullReason
from cw.review_convergence import load_ledger, round_read_mode
from tests._review_convergence_helpers import (
    LOOP_BACKEND,
    commit_file,
    enter_converge_repo,
    fresh_ledger,
    head_sha,
    invoke_converge,
    real_fix,
    round_payload,
    write_ledger,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_LEDGER = ".cw/review-convergence.json"
SHA_A = "a" * 40


@pytest.fixture
def repo(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    return enter_converge_repo(make_git_repo, tmp_path, monkeypatch)


def _basis(*extra: str) -> dict[str, object]:
    result = invoke_converge("basis", *extra)
    assert result.exit_code == 0, result.output
    parsed: dict[str, object] = json.loads(result.output)
    return parsed


def _payload(tmp_path: Path, name: str, sha: str, basis: object = None) -> Path:
    data = round_payload("loop", LOOP_BACKEND, sha, real_fix())
    if basis is not None:
        data["basis"] = basis
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_no_ledger_is_missing_ledger_and_exits_zero(repo: Path) -> None:
    report = _basis()
    assert report["mode"] == "full"
    assert report["full_reason"] == BasisFullReason.MISSING_LEDGER.value
    assert report["next_action"] is None
    assert report["head"] == head_sha(repo)


def test_corrupt_ledger_is_ledger_unreadable(repo: Path) -> None:
    (repo / ".cw" / "review-convergence.json").write_text("{nope", encoding="utf-8")
    report = _basis()
    assert report["full_reason"] == BasisFullReason.LEDGER_UNREADABLE.value
    assert report["next_action"] is None


def test_first_round_is_full_and_loop_round(repo: Path) -> None:
    write_ledger(repo, fresh_ledger())
    report = _basis()
    assert report["mode"] == "full"
    assert report["full_reason"] == BasisFullReason.FIRST_ROUND.value
    assert report["prior_round"] is None
    assert report["next_action"] == "loop_round"


def test_head_option_overrides_head(repo: Path) -> None:
    write_ledger(repo, fresh_ledger())
    assert _basis("--head", SHA_A)["head"] == SHA_A


def test_not_a_repo_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "plain"
    empty.mkdir()
    monkeypatch.chdir(empty)
    result = invoke_converge("basis")
    assert result.exit_code == 1


def test_echo_round_trip_records_a_delta(repo: Path, tmp_path: Path) -> None:
    write_ledger(repo, fresh_ledger())
    first_head = head_sha(repo)
    round_one = _payload(tmp_path, "one.json", first_head, _basis())
    assert invoke_converge("record-round", str(round_one)).exit_code == 0

    second_head = commit_file(repo, "two.py", "x = 'two'\n")
    report = _basis()
    assert report["mode"] == "delta"
    assert report["prior_head"] == first_head
    assert report["prior_round"] == 1
    assert report["head"] == second_head

    round_two = _payload(tmp_path, "two.json", second_head, report)
    result = invoke_converge("record-round", str(round_two))
    assert result.exit_code == 0, result.output
    stored = load_ledger(repo / _LEDGER)
    assert stored is not None
    assert stored.rounds[1].basis is not None
    assert stored.rounds[1].basis.mode == "delta"
    assert stored.rounds[1].basis.prior_head == first_head
    assert round_read_mode(stored.rounds[1]) == "delta"


def test_stale_echo_is_refused_and_writes_nothing(repo: Path, tmp_path: Path) -> None:
    write_ledger(repo, fresh_ledger())
    head = head_sha(repo)
    assert (
        invoke_converge(
            "record-round", str(_payload(tmp_path, "one.json", head, _basis()))
        ).exit_code
        == 0
    )
    before = (repo / _LEDGER).read_bytes()

    stale = {"mode": "delta", "prior_head": head, "prior_round": 1}
    result = invoke_converge(
        "record-round", str(_payload(tmp_path, "stale.json", head, stale))
    )
    assert result.exit_code == 1
    assert (
        "basis no longer matches the convergence ledger; rerun review" in result.output
    )
    assert (repo / _LEDGER).read_bytes() == before
