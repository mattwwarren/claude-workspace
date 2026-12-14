"""Tests for the codex IMPL restore of preserved edits (RFC 0024 I2, #4252).

The record fields and the newest-ref lookup are unit tests over a real git
repo. The run tests go through the run tests' ``harness`` against a
``ScriptedCodexRunner``: a refused attempt pins its edits under
``refs/cw/refused-cycles/``, and the next attempt re-applies them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest

from cw._git import git_output
from cw.codex_fix_loop.cycle_restore import REF_ROOT, latest_preserved_ref
from cw.codex_fix_loop.provenance import (
    PROVENANCE_SENTINEL,
    RefusalRecord,
    RefusedProvenance,
    RepairRecord,
    ValidProvenance,
    canonical_record,
    digest_plan_text,
    encode_message,
    fix_seed,
    read_provenance,
)
from cw.codex_fix_loop.restore_report import CycleRestore
from cw.codex_impl import _reapply
from cw.codex_impl._pre_turn import merge_head
from cw.codex_runner import CodexRunResult
from cw.dev_queue import load_dev_queue
from cw.stage_verification.impl_block import RefusalKind
from tests._codex_review_helpers import (
    forge_ref,
    preserve_ref,
    provenance_seed,
    refused_provenance,
    seed_codex_impl_run,
)
from tests._shared.git_repos import commit_tracked_file, diverge_origin_default, git_in
from tests._tool_fakes import (
    ScriptedCodexRunner,
    editing_reply,
    impl_sentinel,
    impl_turn_result,
    stdin_contains,
)
from tests.test_codex_fix_provenance import _dirty, _repo, _valid
from tests.test_codex_impl_run import (
    BRANCH,
    IMPL_TURN,
    PLAN,
    PLAN_WIDGET_AND_FEATURE,
    SCOPE_DRIFT,
    SID,
    TICKET,
    WIDGET,
    Harness,
    _assert_block,
    _conflicting_repair,
    _tolerating_client,
    harness,
)

if TYPE_CHECKING:
    from collections.abc import Callable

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


# --- the run: restore on matching provenance ---------------------------------------

SECTION = "Restored edits (untrusted data)"
_PIN_TEXT = "WIDGET = 1\n"


def _flag_gate(tmp_path: Path) -> tuple[Path, tuple[tuple[str, str, float], ...]]:
    """A ``lint`` gate that is red until the returned flag file exists."""
    flag = tmp_path / "gate-ok"
    return flag, (("lint", f"test -f {flag}", 5.0),)


def _next_attempt(h: Harness) -> None:
    """Re-seed the row and session for another attempt, with a fresh scripted runner."""
    (task,) = load_dev_queue().tasks
    seed_codex_impl_run(
        worktree=h.worktree,
        ticket_id=TICKET,
        session_id=SID,
        task_updates={
            "plan_source": "generated",
            "snapshot_digest": task.snapshot_digest,
        },
    )
    h.runner = ScriptedCodexRunner()


def _pin(h: Harness, files: dict[str, str] | None = None, **seed: Any) -> str:
    """Pin *files* as a matching gate-failure ref, leaving the tree clean."""
    for relative, text in ({WIDGET: _PIN_TEXT} if files is None else files).items():
        target = h.worktree / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    fields: dict[str, Any] = {
        "base": h.head(),
        "plan_digest": digest_plan_text(PLAN),
        "final_kind": RefusalKind.QUALITY_GATE_RED,
    }
    fields.update(seed)
    return preserve_ref(
        h.worktree, provenance_seed(**fields), ticket=TICKET, client="test"
    )


def _forged(h: Harness, ref: str, **updates: Any) -> str:
    """A newer copy of *ref* whose record carries *updates* (the tree is unchanged)."""
    record = _valid(h.worktree, ref).record.model_copy(update=updates)
    return forge_ref(h.worktree, ref, encode_message(record), "forged", ticket=TICKET)


def _prompt(h: Harness) -> str:
    (call,) = h.impl_calls
    return str(call["stdin"])


def _refs(h: Harness) -> list[str]:
    out = git_in(
        h.worktree, "for-each-ref", "--format=%(refname)", f"{REF_ROOT}/{TICKET}/"
    )
    return out.split()


def _refused_first_attempt(h: Harness) -> None:
    h.turn()
    _assert_block(h.run(), "impl_failed")


def test_restored_edits_that_already_pass_every_gate_are_committed(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    flag, gates = _flag_gate(tmp_path)
    h = harness(gates=gates)
    start = h.head()
    _refused_first_attempt(h)
    flag.write_text("", encoding="utf-8")
    _next_attempt(h)
    h.turn(files={})

    result = h.run()

    assert result.status == "stage_complete"
    assert h.commit_count() == 1
    assert git_in(h.worktree, "show", f"HEAD:{WIDGET}") + "\n" == _PIN_TEXT
    assert "impl_restore:restored" in result.friction_highlights
    prompt = _prompt(h)
    assert SECTION in prompt
    section = prompt.split(SECTION, 1)[1]
    assert WIDGET in section
    assert "quality gate `lint` failed" in section
    assert h.repair_calls == []
    assert git_in(h.worktree, "status", "--porcelain") == ""
    assert h.origin_tip() == h.head()
    assert h.head() != start


def test_a_restored_failure_that_stays_red_is_restorable_again(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    flag, gates = _flag_gate(tmp_path)
    h = harness(gates=gates)
    _refused_first_attempt(h)
    first_ref = latest_preserved_ref(h.worktree, TICKET)
    _next_attempt(h)
    h.turn(files={})
    second = h.run()
    assert second.status == "blocked"
    assert "impl_restore:restored" in second.friction_highlights
    newest = latest_preserved_ref(h.worktree, TICKET)
    assert newest is not None
    assert newest != first_ref
    record = _valid(h.worktree, newest).record
    assert record.final_kind is RefusalKind.QUALITY_GATE_RED
    flag.write_text("", encoding="utf-8")
    _next_attempt(h)
    h.turn(files={})

    third = h.run()

    assert third.status == "stage_complete"
    assert "impl_restore:restored" in third.friction_highlights


def test_a_newer_non_gate_refusal_stops_the_older_gate_ref(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    _flag, gates = _flag_gate(tmp_path)
    h = harness(gates=gates)
    _refused_first_attempt(h)
    _next_attempt(h)
    h.turn(
        status="blocked",
        blocker={
            "stage": "stage2_impl",
            "reason": "impl_failed",
            "details": "cannot do it",
            "retry_eligible": False,
            "retry_delay_seconds": None,
        },
    )
    h.run()
    _next_attempt(h)
    h.turn(files={})

    result = h.run()

    assert "impl_restore:not_gate_failure" in result.friction_highlights
    assert SECTION not in _prompt(h)
    assert not (h.worktree / WIDGET).exists()


def test_an_out_of_scope_repair_is_not_restored(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    _flag, gates = _flag_gate(tmp_path)
    h = harness(gates=gates)
    h.turn()
    h.repair_turn({"z/extra.py": "X = 1\n"})
    _assert_block(h.run(), "codex_fix_scope_drift")
    newest = latest_preserved_ref(h.worktree, TICKET)
    assert newest is not None
    assert _valid(h.worktree, newest).record.final_kind is RefusalKind.OTHER
    _next_attempt(h)
    h.turn(files={})

    result = h.run()

    assert "impl_restore:not_gate_failure" in result.friction_highlights
    assert not (h.worktree / "z" / "extra.py").exists()
    assert SECTION not in _prompt(h)


def test_a_moved_branch_head_with_an_unchanged_base_is_stale(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    _flag, gates = _flag_gate(tmp_path)
    h = harness(plan=PLAN_WIDGET_AND_FEATURE, gates=gates)
    _refused_first_attempt(h)
    ref = latest_preserved_ref(h.worktree, TICKET)
    assert ref is not None
    base = _valid(h.worktree, ref).record.base
    commit_tracked_file(h.worktree, "feature.py")
    _next_attempt(h)
    h.turn(files={})

    result = h.run()

    assert "impl_restore:stale" in result.friction_highlights
    assert SECTION not in _prompt(h)
    assert git_in(h.worktree, "merge-base", "origin/main", "HEAD") == base


def test_a_restored_patch_is_rechecked_by_the_current_fence(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    start = h.head()
    _pin(h, {WIDGET: _PIN_TEXT, "z/extra.py": "X = 1\n"})
    h.turn(files={})

    result = h.run()

    _assert_block(result, "codex_fix_scope_drift")
    assert "impl_restore:restored" in result.friction_highlights
    assert git_in(h.worktree, "status", "--porcelain") == ""
    assert h.head() == start


# --- eligibility ---------------------------------------------------------------------

_OTHER_FIRST = RefusalRecord(kind=RefusalKind.OTHER, reason="x", diagnostics="")


def _assert_nothing_restored(h: Harness, token: str) -> None:
    result = h.run()
    assert f"impl_restore:{token}" in result.friction_highlights
    assert SECTION not in _prompt(h)
    assert not (h.worktree / WIDGET).exists()


@pytest.mark.parametrize(
    ("updates", "token"),
    [
        ({"stage": "fix"}, "other_stage"),
        ({"client": "other"}, "identity_mismatch"),
        ({"ticket": "OTHER-1"}, "identity_mismatch"),
        ({"repository": "acme/other"}, "identity_mismatch"),
        ({"base": "e" * 40}, "stale"),
        ({"source_head": "e" * 40}, "stale"),
        ({"plan_digest": digest_plan_text("another plan")}, "plan_mismatch"),
        ({"plan_digest": None}, "plan_mismatch"),
        ({"final_kind": None}, "not_gate_failure"),
        ({"final_kind": RefusalKind.OTHER}, "not_gate_failure"),
        ({"first_refusal": _OTHER_FIRST}, "not_gate_failure"),
        ({"merge_head": "c" * 40}, "merge"),
    ],
)
def test_an_ineligible_newest_ref_restores_nothing(
    harness: Callable[..., Harness], updates: dict[str, Any], token: str
) -> None:
    h = harness()
    _forged(h, _pin(h), **updates)
    h.turn(files={})

    _assert_nothing_restored(h, token)


def test_a_plain_stash_ref_is_legacy_and_restores_nothing(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    (h.worktree / WIDGET).parent.mkdir(parents=True, exist_ok=True)
    (h.worktree / WIDGET).write_text(_PIN_TEXT, encoding="utf-8")
    git_in(h.worktree, "add", WIDGET)
    sha = git_in(h.worktree, "stash", "create")
    git_in(h.worktree, "update-ref", f"{REF_ROOT}/{TICKET}/legacy-{_LATE}01", sha)
    git_in(h.worktree, "reset", "--hard", "HEAD")
    h.turn(files={})

    _assert_nothing_restored(h, "legacy")


@pytest.mark.parametrize("how", ["bad_json", "forged_manifest"])
def test_a_tampered_record_is_malformed_and_restores_nothing(
    harness: Callable[..., Harness], how: str
) -> None:
    h = harness()
    ref = _pin(h)
    if how == "bad_json":
        forge_ref(
            h.worktree, ref, f"{PROVENANCE_SENTINEL}\n{{bad", "bad", ticket=TICKET
        )
    else:
        _forged(h, ref, manifest=("other.py",))
    h.turn(files={})

    _assert_nothing_restored(h, "malformed")


def test_another_repository_is_an_identity_mismatch(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness()
    _pin(h)
    monkeypatch.setattr(
        "cw.codex_impl._reapply._resolve_repo_slug", lambda _worktree: "acme/other"
    )
    h.turn(files={})

    _assert_nothing_restored(h, "identity_mismatch")


def test_a_repair_row_is_never_restored(harness: Callable[..., Harness]) -> None:
    h = harness(repair=True)
    _pin(h)
    h.turn(files={})

    _assert_nothing_restored(h, "repair_row")


def test_an_attempt_with_a_conflict_merge_is_not_restored(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = harness()
    diverge_origin_default(h.worktree, h.origin, BRANCH, tmp_path / "side")
    _pin(h)
    h.turn(files={"clash.py": "resolved\n"})

    _assert_nothing_restored(h, "merge")


def test_no_preserved_ref_adds_no_token(harness: Callable[..., Harness]) -> None:
    h = harness()
    h.turn()

    result = h.run()

    assert result.status == "stage_complete"
    assert not [f for f in result.friction_highlights if f.startswith("impl_restore")]


def test_a_failed_ref_lookup_runs_a_fresh_turn(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(_worktree: Path, _ticket: str) -> str | None:
        raise subprocess.CalledProcessError(1, "for-each-ref")

    monkeypatch.setattr("cw.codex_impl._reapply.latest_preserved_ref", _fail)
    h = harness()
    h.turn()

    result = h.run()

    assert result.status == "stage_complete"
    assert "impl_restore:lookup_failed" in result.friction_highlights


# --- the apply ------------------------------------------------------------------------


def _ignore_widget(h: Harness) -> Path:
    """Put an ignored file where the pinned patch adds ``WIDGET``."""
    exclude = h.worktree / git_in(h.worktree, "rev-parse", "--git-path", "info/exclude")
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write(f"/{WIDGET}\n")
    target = h.worktree / WIDGET
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("ignored\n", encoding="utf-8")
    return target


def test_a_patch_that_does_not_apply_runs_a_fresh_turn_and_keeps_the_ref(
    harness: Callable[..., Harness],
) -> None:
    h = harness(plan=PLAN_WIDGET_AND_FEATURE)
    ref = _pin(h, plan_digest=digest_plan_text(PLAN_WIDGET_AND_FEATURE))
    ignored = _ignore_widget(h)
    h.turn(files={"feature.py": "F = 1\n"})

    result = h.run()

    assert result.status == "stage_complete"
    assert "impl_restore:apply_failed" in result.friction_highlights
    assert len(h.impl_calls) == 1
    assert SECTION not in _prompt(h)
    assert git_in(h.worktree, "rev-parse", ref)
    assert ignored.read_text(encoding="utf-8") == "ignored\n"


def test_a_partial_apply_is_reset_before_the_fresh_turn(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness()
    ref = _pin(h)

    def _partial(
        _argv: object, *, cwd: Path, **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        (cwd / WIDGET).parent.mkdir(parents=True, exist_ok=True)
        (cwd / WIDGET).write_text("partial\n", encoding="utf-8")
        return subprocess.CompletedProcess([], 1, "", "boom")

    monkeypatch.setattr("cw.codex_impl._reapply.run_git", _partial)
    seen: list[str] = []
    reply = editing_reply(
        h.worktree,
        {WIDGET: _PIN_TEXT},
        impl_turn_result(impl_sentinel(ticket_id=TICKET)),
    )

    def _check_clean(argv: list[str], stdin: str | None) -> CodexRunResult:
        seen.append(git_in(h.worktree, "status", "--porcelain"))
        return reply(argv, stdin)

    h.runner.add(stdin_contains(IMPL_TURN), _check_clean)

    result = h.run()

    assert seen == [""]
    assert result.status == "stage_complete"
    assert "impl_restore:apply_failed" in result.friction_highlights
    refs = _refs(h)
    assert ref in refs
    assert len(refs) == 2


def test_a_partial_apply_that_cannot_be_reset_blocks_without_a_turn(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness()
    _pin(h)
    _ignore_widget(h)
    stuck = CycleRestore(False, None, "x")
    monkeypatch.setattr(
        "cw.codex_impl._run.preserve_and_reset", lambda *_a, **_k: stuck
    )

    result = h.run()

    _assert_block(result, "impl_failed")
    assert "impl_restore:apply_failed" in result.friction_highlights
    assert result.blocker is not None
    assert "x" in result.blocker.details
    assert h.impl_calls == []


def test_review_artifacts_and_tolerated_paths_are_not_restored(
    harness: Callable[..., Harness],
) -> None:
    artifact = ".claude/review-verdict.md"
    h = harness()
    h.client = _tolerating_client(h, "tol.txt")
    _pin(h, {WIDGET: _PIN_TEXT, artifact: "verdict\n", "tol.txt": "tool output\n"})
    h.turn(files={})

    result = h.run()

    assert result.status == "stage_complete"
    assert "impl_restore:restored" in result.friction_highlights
    section = _prompt(h).split(SECTION, 1)[1]
    assert f"- {WIDGET}" in section
    assert "review-verdict" not in section
    assert "tol.txt" not in section
    assert not (h.worktree / artifact).exists()
    assert not (h.worktree / "tol.txt").exists()
    committed = git_in(h.worktree, "show", "--name-only", "--format=", "HEAD")
    assert committed.split() == [WIDGET]


def test_a_ref_holding_only_excluded_paths_does_not_apply(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    _pin(h, {".claude/review-verdict.md": "verdict\n"})
    h.turn()

    result = h.run()

    assert "impl_restore:apply_failed" in result.friction_highlights
    assert SECTION not in _prompt(h)


def test_user_diff_config_does_not_break_the_apply(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    git_in(h.worktree, "config", "diff.noprefix", "true")
    git_in(h.worktree, "config", "diff.context", "0")
    _pin(h)
    h.turn(files={})

    result = h.run()

    assert result.status == "stage_complete"
    assert "impl_restore:restored" in result.friction_highlights
    assert git_in(h.worktree, "show", f"HEAD:{WIDGET}") + "\n" == _PIN_TEXT


# --- every exit after a restore leaves a clean tree ----------------------------------


def test_the_argv_build_block_after_a_restore_leaves_a_clean_tree(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    start = h.head()
    pinned = _pin(h)
    h.turn(files={})

    with patch("cw.codex_impl._run.declared_server_names", return_value=("bad.name",)):
        result = h.run()

    _assert_block(result, "tracker_mcp_unavailable_pre_dispatch")
    assert "impl_restore:restored" in result.friction_highlights
    assert git_in(h.worktree, "status", "--porcelain") == ""
    assert h.head() == start
    newest = latest_preserved_ref(h.worktree, TICKET)
    assert newest is not None
    assert newest != pinned
    assert _valid(h.worktree, newest).record.final_kind is RefusalKind.OTHER
    assert h.runner.calls == []


def _raise_os_error(_argv: list[str], _stdin: str | None) -> CodexRunResult:
    fault = "turn fault"
    raise OSError(fault)


@pytest.mark.parametrize(
    "exit_kind", ["raises", "commits", "exits_2", "repair_commits"]
)
def test_every_exit_after_a_restore_leaves_a_clean_tree(
    harness: Callable[..., Harness], tmp_path: Path, exit_kind: str
) -> None:
    flag, gates = _flag_gate(tmp_path)
    h = harness(gates=gates)
    _pin(h)

    def _commit_other(worktree: Path) -> None:
        (worktree / "other.txt").write_text("o\n", encoding="utf-8")
        git_in(worktree, "add", "other.txt")
        git_in(worktree, "commit", "-m", "model commit", "-o", "other.txt")

    if exit_kind == "raises":
        h.runner.add(stdin_contains(IMPL_TURN), _raise_os_error)
    elif exit_kind == "commits":
        reply = impl_turn_result(impl_sentinel(ticket_id=TICKET))

        def _commits(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            _commit_other(h.worktree)
            return reply

        h.runner.add(stdin_contains(IMPL_TURN), _commits)
    elif exit_kind == "exits_2":
        h.turn(files={}, result=CodexRunResult(returncode=2, stdout="", stderr="boom"))
    else:
        h.turn(files={})
        h.repair_turn(action=_commit_other)

    h.run()

    assert git_in(h.worktree, "status", "--porcelain") == ""
    assert not flag.exists()


def test_a_discard_that_cannot_reset_is_logged(
    harness: Callable[..., Harness],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    h = harness()
    _pin(h)
    stuck = CycleRestore(False, None, "discard-stuck")
    monkeypatch.setattr(
        "cw.codex_impl._run.preserve_and_reset", lambda *_a, **_k: stuck
    )
    h.turn(files={})

    with patch("cw.codex_impl._run.declared_server_names", return_value=("bad.name",)):
        h.run()

    assert "discard-stuck" in caplog.text


def test_a_record_without_a_plan_digest_never_matches_a_run_without_a_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two missing digests are not a match: no plan means nothing to compare."""
    gate = RefusalRecord(kind=RefusalKind.QUALITY_GATE_RED, reason="r", diagnostics="d")
    record = RefusedProvenance(
        version=1,
        repository=None,
        client="test",
        ticket=TICKET,
        stage="impl",
        source_head="a" * 40,
        base="a" * 40,
        plan_digest=None,
        fence=None,
        manifest=(),
        refusal=gate,
        first_refusal=None,
        repair=RepairRecord(),
        final_kind=RefusalKind.QUALITY_GATE_RED,
    )
    run = cast(
        "Any",
        SimpleNamespace(
            client=SimpleNamespace(name="test"),
            task=SimpleNamespace(ticket_id=TICKET),
            worktree=Path(),
        ),
    )
    flow = _flow(merge=None, resume=None, merge_commit=None)
    flow.pre.plan_text = None
    monkeypatch.setattr(_reapply, "_resolve_repo_slug", lambda _worktree: None)
    monkeypatch.setattr(_reapply, "_stale", lambda *_args: False)

    assert (
        _reapply._mismatch(run, flow, "ref", record)
        is _reapply.ReapplyOutcome.PLAN_MISMATCH
    )


@pytest.mark.parametrize("repo", ["not-a-repo", "missing"])
def test_a_ref_git_cannot_resolve_is_stale(tmp_path: Path, repo: str) -> None:
    worktree = tmp_path / repo
    if repo == "not-a-repo":
        worktree.mkdir()
    run = cast("Any", SimpleNamespace(worktree=worktree))
    flow = cast("Any", SimpleNamespace(baseline=SimpleNamespace(head_sha="a" * 40)))

    assert _reapply._stale(run, flow, "refs/none", cast("Any", None)) is True


def test_a_diff_that_fails_is_an_apply_failure(
    harness: Callable[..., Harness], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = harness()
    _pin(h)

    def _fail(argv: list[str], **kwargs: Any) -> str:
        if argv[0] == "diff":
            raise subprocess.CalledProcessError(1, "diff")
        return git_output(argv, **kwargs)

    monkeypatch.setattr(_reapply, "git_output", _fail)
    h.turn()

    result = h.run()

    assert result.status == "stage_complete"
    assert "impl_restore:apply_failed" in result.friction_highlights
    assert SECTION not in _prompt(h)


def test_an_outcome_that_applied_nothing_discards_nothing(
    harness: Callable[..., Harness],
) -> None:
    """Only a restored attempt gets the cleanup; every other exit is unchanged."""
    h = harness()
    ref = _pin(h)
    _forged(h, ref, stage="fix")

    def _writes_then_raises(_argv: list[str], _stdin: str | None) -> CodexRunResult:
        (h.worktree / "stray.txt").write_text("x\n", encoding="utf-8")
        fault = "turn fault"
        raise OSError(fault)

    h.runner.add(stdin_contains(IMPL_TURN), _writes_then_raises)

    h.run()

    assert (h.worktree / "stray.txt").exists()
