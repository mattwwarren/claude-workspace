"""Tests for the codex IMPL restore of preserved edits (RFC 0024 I2, #4252).

The record fields and the newest-ref lookup are unit tests over a real git
repo. The run tests go through the run tests' ``harness`` against a
``ScriptedCodexRunner``: a refused attempt pins its edits under
``refs/cw/refused-cycles/``, and the next attempt re-applies them.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from cw.codex_fix_loop.cycle_restore import REF_ROOT, latest_preserved_ref
from cw.codex_fix_loop.provenance import (
    PROVENANCE_SENTINEL,
    ValidProvenance,
    canonical_record,
    fix_seed,
    read_provenance,
)
from cw.codex_impl._pre_turn import merge_head
from cw.codex_runner import CodexRunResult
from cw.stage_verification.impl_block import RefusalKind
from tests._codex_review_helpers import (
    forge_ref,
    preserve_ref,
    provenance_seed,
    refused_provenance,
)
from tests._shared.git_repos import commit_tracked_file, git_in
from tests.test_codex_fix_provenance import _dirty, _repo, _valid
from tests.test_codex_impl_run import (
    SCOPE_DRIFT,
    WIDGET,
    Harness,
    _conflicting_repair,
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

_LATE = "20990101T0000000000"
_NEEDS_FIXED = (("lint", f"grep -q FIXED {WIDGET}", 5.0),)


# --- the newest-ref lookup ----------------------------------------------------


def test_latest_preserved_ref_orders_by_stamp_not_reason(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "latest")
    _dirty(repo)
    base = preserve_ref(repo)
    older = forge_ref(repo, base, "x", "cycle-0-zzz", stamp=f"{_LATE}01")
    newer = forge_ref(repo, base, "x", "cycle-0-aaa", stamp=f"{_LATE}02")
    # A ref with no trailing stamp is not one cw wrote: it never wins.
    git_in(repo, "update-ref", f"{REF_ROOT}/T-1/zzz-unstamped", base)

    assert older > newer
    assert latest_preserved_ref(repo, "T-1") == newer


def test_latest_preserved_ref_is_none_without_a_ref(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "latest-none")
    _dirty(repo)
    preserve_ref(repo)
    git_in(repo, "update-ref", f"{REF_ROOT}/T-1/unstamped", "HEAD")

    assert latest_preserved_ref(repo, "T-2") is None


def test_latest_preserved_ref_reads_a_sanitized_ticket_id(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "latest-sanitized")
    _dirty(repo)

    ref = preserve_ref(repo, ticket="A/B c")

    assert ref.startswith(f"{REF_ROOT}/A-B-c/")
    assert latest_preserved_ref(repo, "A/B c") == ref


# --- the record -----------------------------------------------------------------


def test_the_record_round_trips_final_kind_and_merge_head(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "round-trip")
    _dirty(repo)
    seed = provenance_seed(final_kind=RefusalKind.QUALITY_GATE_RED, merge_head="c" * 40)

    record = _valid(repo, preserve_ref(repo, seed)).record

    assert record.final_kind is RefusalKind.QUALITY_GATE_RED
    assert record.merge_head == "c" * 40


def test_a_record_without_the_new_fields_reads_valid_with_none(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "old-record")
    _dirty(repo)
    ref = preserve_ref(repo, provenance_seed(final_kind=RefusalKind.RUFF))
    data = json.loads(canonical_record(_valid(repo, ref).record))
    data.pop("final_kind")
    data.pop("merge_head")
    old = forge_ref(repo, ref, f"{PROVENANCE_SENTINEL}\n{json.dumps(data)}", "old")

    read = read_provenance(repo, old)

    assert isinstance(read, ValidProvenance)
    assert read.record.final_kind is None
    assert read.record.merge_head is None


def test_a_ref_stays_valid_after_head_moves(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "head-moves")
    _dirty(repo)
    ref = preserve_ref(repo)

    commit_tracked_file(repo, "other.py")

    assert isinstance(read_provenance(repo, ref), ValidProvenance)


def test_a_fix_seed_records_neither_field(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "fix-seed")
    _dirty(repo)
    seed = fix_seed(
        repo,
        base_branch="main",
        plan_text="the plan",
        allowed_files=None,
        diagnostics="drift",
        fallback_base="f" * 40,
    )

    record = _valid(repo, preserve_ref(repo, seed)).record

    assert record.stage == "fix"
    assert record.final_kind is None
    assert record.merge_head is None


@pytest.mark.parametrize(
    ("repair_result", "expected"),
    [
        ("red", RefusalKind.QUALITY_GATE_RED),
        ("launch_failed", RefusalKind.OTHER),
    ],
)
def test_the_seed_records_final_kind(
    harness: Callable[..., Harness], repair_result: str, expected: RefusalKind
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    if repair_result == "red":
        h.repair_turn({WIDGET: "WIDGET = 2\n"})
    else:
        h.repair_turn(result=CodexRunResult(returncode=2, stdout="", stderr="boom"))
    h.run()

    record = refused_provenance(h.worktree)

    assert record.refusal.kind is RefusalKind.REPAIR_FAILED
    assert record.final_kind is expected


def test_a_refusal_during_a_merge_records_merge_head(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = harness(repair=True, scope=(1, SCOPE_DRIFT, ""))
    _conflicting_repair(h, tmp_path)
    merged = git_in(h.origin, "rev-parse", "main")
    h.turn(files={"clash.py": "resolved\n"})
    h.run()

    record = refused_provenance(h.worktree)

    assert record.merge_head == merged


def _flow(*, merge: object, resume: object, merge_commit: str | None) -> Any:
    pre = SimpleNamespace(resume=resume, merge_commit=merge_commit)
    return cast("Any", SimpleNamespace(merge=merge, pre=pre))


def test_merge_head_is_none_without_a_merge() -> None:
    flow = _flow(merge=None, resume=None, merge_commit="a" * 40)

    assert merge_head(flow) is None


def test_merge_head_is_the_probed_commit_for_a_merge_cw_started() -> None:
    flow = _flow(merge=object(), resume=None, merge_commit="a" * 40)

    assert merge_head(flow) == "a" * 40


def test_merge_head_is_the_adopted_merges_own_commit() -> None:
    adopted = SimpleNamespace(merge=SimpleNamespace(merge_head="b" * 40))
    flow = _flow(merge=object(), resume=adopted, merge_commit=None)

    assert merge_head(flow) == "b" * 40
