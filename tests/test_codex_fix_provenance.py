"""Unit tests for ``cw.codex_fix_loop.provenance`` (RFC 0024 I1, #4248).

Real git through ``make_git_repo``: a preserved refusal embeds its provenance
record in the stash commit message, and ``read_provenance`` reads it back.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cw.codex_fix_loop import cycle_restore, provenance
from cw.codex_fix_loop.cycle_restore import REF_ROOT
from cw.codex_fix_loop.provenance import (
    PROVENANCE_SENTINEL,
    LegacyProvenance,
    MalformedProvenance,
    ProvenanceSeed,
    RefusalRecord,
    RepairRecord,
    ValidProvenance,
    canonical_record,
    digest_plan_text,
    encode_message,
    fix_seed,
    provenance_sha256,
    read_provenance,
    refusal_record,
)
from cw.models.enums import OrchestratorEventType
from cw.stage_verification.impl_block import RefusalKind
from cw.stage_verification.posted_text import (
    POSTED_TEXT_MAX_CHARS,
    TRUNCATION_MARKER,
    WITHHELD,
)
from tests._codex_review_helpers import (
    PROVENANCE_BASE,
    exclude_cw_dir,
    forge_ref,
    preserve_ref,
    provenance_seed,
)
from tests._shared.git_repos import git_in

_ORIGIN = "https://github.com/acme/widgets.git"


def _repo(make_git_repo: Callable[..., Path], name: str) -> Path:
    repo = make_git_repo(name)
    exclude_cw_dir(repo)
    (repo / "tracked.py").write_text("a = 1\n", encoding="utf-8")
    git_in(repo, "add", "tracked.py")
    git_in(repo, "commit", "-m", "base")
    return repo


def _dirty(repo: Path) -> None:
    (repo / "tracked.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "new.py").write_text("n = 1\n", encoding="utf-8")


def _valid(repo: Path, ref: str) -> ValidProvenance:
    read = read_provenance(repo, ref)
    assert isinstance(read, ValidProvenance), read
    return read


def test_a_record_round_trips_through_the_stash_message(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "round-trip")
    start = git_in(repo, "rev-parse", "HEAD")
    _dirty(repo)
    first = RefusalRecord(
        kind=RefusalKind.QUALITY_GATE_RED, reason="impl_failed", diagnostics="lint red"
    )
    seed = provenance_seed(
        kind=RefusalKind.REPAIR_FAILED,
        diagnostics="still red",
        first_refusal=first,
        repair=RepairRecord(attempted=True, outcome="refused"),
    )

    record = _valid(repo, preserve_ref(repo, seed)).record

    assert record.version == 1
    assert record.stage == "impl"
    assert record.client == "C-1"
    assert record.ticket == "T-1"
    assert record.source_head == start
    assert record.base == PROVENANCE_BASE
    assert record.plan_digest == digest_plan_text("the plan")
    assert record.fence == ("new.py", "tracked.py")
    assert record.manifest == ("new.py", "tracked.py")
    assert record.refusal == RefusalRecord(
        kind=RefusalKind.REPAIR_FAILED, reason="impl_failed", diagnostics="still red"
    )
    assert record.first_refusal == first
    assert record.repair == RepairRecord(attempted=True, outcome="refused")
    assert record.repository is None


def test_a_none_fence_and_plan_digest_round_trip(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "none-fence")
    _dirty(repo)
    seed = ProvenanceSeed(
        stage="fix",
        base=PROVENANCE_BASE,
        plan_digest=None,
        fence=None,
        kind=RefusalKind.OTHER,
        diagnostics="",
    )

    record = _valid(repo, preserve_ref(repo, seed)).record

    assert record.stage == "fix"
    assert record.fence is None
    assert record.plan_digest is None
    assert record.first_refusal is None
    assert record.repair == RepairRecord()


def test_the_record_is_inside_the_pinned_commit_object(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "in-object")
    _dirty(repo)

    ref = preserve_ref(repo)

    record = _valid(repo, ref).record
    raw = git_in(repo, "cat-file", "commit", ref)
    assert PROVENANCE_SENTINEL in raw
    assert canonical_record(record) in raw
    assert json.loads(canonical_record(record))["ticket"] == "T-1"
    assert (
        provenance_sha256(record)
        == hashlib.sha256(canonical_record(record).encode("utf-8")).hexdigest()
    )
    assert (
        encode_message(record) == f"{PROVENANCE_SENTINEL}\n{canonical_record(record)}"
    )


def test_a_plain_stash_ref_reads_legacy(make_git_repo: Callable[..., Path]) -> None:
    repo = _repo(make_git_repo, "legacy")
    (repo / "tracked.py").write_text("a = 3\n", encoding="utf-8")
    sha = git_in(repo, "stash", "create")
    ref = f"{REF_ROOT}/T-1/legacy"
    git_in(repo, "update-ref", ref, sha)

    assert read_provenance(repo, ref) == LegacyProvenance()


def test_a_manifest_that_disagrees_with_the_tree_reads_malformed(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "bad-manifest")
    _dirty(repo)
    ref = preserve_ref(repo)
    record = _valid(repo, ref).record
    forged = record.model_copy(update={"manifest": ("tracked.py",)})
    forged_ref = forge_ref(repo, ref, encode_message(forged), "forged")

    read = read_provenance(repo, forged_ref)

    assert isinstance(read, MalformedProvenance)
    assert "manifest" in read.why


def _mutate(record_json: str, how: str) -> str:
    data = json.loads(record_json)
    if how == "version":
        data["version"] = 2
    elif how == "missing-version":
        data.pop("version")
    elif how == "extra":
        data["surprise"] = True
    elif how == "bad-kind":
        data["refusal"]["kind"] = "nonsense"
    elif how == "bad-json":
        return record_json[:-1]
    return json.dumps(data)


@pytest.mark.parametrize(
    "how", ["version", "missing-version", "extra", "bad-kind", "bad-json"]
)
def test_an_unknown_version_extra_field_or_bad_json_reads_malformed(
    make_git_repo: Callable[..., Path], how: str
) -> None:
    repo = _repo(make_git_repo, f"malformed-{how}")
    _dirty(repo)
    ref = preserve_ref(repo)
    mutated = _mutate(canonical_record(_valid(repo, ref).record), how)
    bad_ref = forge_ref(repo, ref, f"{PROVENANCE_SENTINEL}\n{mutated}", f"bad-{how}")

    assert isinstance(read_provenance(repo, bad_ref), MalformedProvenance)


def test_a_sentinel_with_no_record_line_reads_malformed(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "no-record")
    _dirty(repo)
    ref = preserve_ref(repo)
    bare = forge_ref(repo, ref, PROVENANCE_SENTINEL, "bare")

    assert isinstance(read_provenance(repo, bare), MalformedProvenance)


def test_trailing_text_after_the_record_reads_malformed(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "trailing")
    _dirty(repo)
    ref = preserve_ref(repo)
    message = f"{encode_message(_valid(repo, ref).record)}\nextra"
    trailing = forge_ref(repo, ref, message, "trailing")

    assert isinstance(read_provenance(repo, trailing), MalformedProvenance)


def test_a_missing_ref_reads_malformed(make_git_repo: Callable[..., Path]) -> None:
    repo = _repo(make_git_repo, "missing")

    read = read_provenance(repo, f"{REF_ROOT}/T-1/absent")

    assert isinstance(read, MalformedProvenance)


def test_the_manifest_lists_both_sides_of_a_rename(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "rename")
    git_in(repo, "mv", "tracked.py", "renamed.py")

    record = _valid(repo, preserve_ref(repo)).record

    assert record.manifest == ("renamed.py", "tracked.py")


def test_diagnostics_are_redacted_and_capped_at_the_posted_limit() -> None:
    value = "hunter2-hunter2"
    text = f"password = {value}\n" + "\n".join(f"line {i}" for i in range(2000))

    record = refusal_record(RefusalKind.OTHER, "impl_failed", text)

    assert value not in record.diagnostics
    assert WITHHELD in record.diagnostics
    assert record.diagnostics.endswith(TRUNCATION_MARKER)
    assert len(record.diagnostics) <= POSTED_TEXT_MAX_CHARS + len(TRUNCATION_MARKER)
    assert record.kind is RefusalKind.OTHER
    assert record.reason == "impl_failed"


def test_the_plan_digest_accepts_non_ascii_text() -> None:
    text = "plan é中文 \U0001f600"

    assert digest_plan_text(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert digest_plan_text(None) is None


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        (_ORIGIN, "acme/widgets"),
        ("git@github.com:acme/widgets.git", "acme/widgets"),
        ("https://gitlab.example.com/acme/widgets.git", None),
        (None, None),
    ],
)
def test_repository_is_the_github_slug_or_none(
    make_git_repo: Callable[..., Path], origin: str | None, expected: str | None
) -> None:
    repo = _repo(make_git_repo, "slug")
    if origin is not None:
        git_in(repo, "remote", "add", "origin", origin)
    _dirty(repo)

    record = _valid(repo, preserve_ref(repo)).record

    assert record.repository == expected


def test_an_oversize_record_is_written_through_commit_tree(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "oversize")
    # Past one argument's limit (131072 bytes), so an argv message would fail.
    names = [f"{'d' * 150}{index:04d}.txt" for index in range(900)]
    for name in names:
        (repo / name).write_text("x\n", encoding="utf-8")

    ref = preserve_ref(repo)

    record = _valid(repo, ref).record
    assert record.manifest == tuple(sorted(names))
    assert len(encode_message(record).encode("utf-8")) > 100_000
    assert git_in(repo, "status", "--porcelain") == ""


def test_the_preserved_event_carries_the_provenance_fields(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(make_git_repo, "event")
    calls: list[tuple[Any, dict[str, Any]]] = []

    def _record(
        event_type: Any, payload: dict[str, Any] | None = None, **_: Any
    ) -> None:
        calls.append((event_type, payload or {}))

    monkeypatch.setattr(cycle_restore, "record_event", _record)
    _dirty(repo)

    ref = preserve_ref(repo)

    record = _valid(repo, ref).record
    assert len(calls) == 1
    event_type, payload = calls[0]
    assert event_type is OrchestratorEventType.CODEX_FIX_CYCLE_PRESERVED
    assert payload["stage"] == "impl"
    assert payload["refusal_kind"] == "quality_gate_red"
    assert payload["provenance_version"] == 1
    assert payload["provenance_sha256"] == provenance_sha256(record)
    assert payload["ref_object"] == git_in(repo, "rev-parse", ref)


def test_fix_seed_uses_the_merge_base_of_the_loop_diff_base(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "fix-seed")
    head = git_in(repo, "rev-parse", "HEAD")

    seed = fix_seed(
        repo,
        base_branch="main",
        plan_text="the plan",
        allowed_files=frozenset({"tracked.py"}),
        diagnostics="drift",
        fallback_base="f" * 40,
    )

    assert seed.stage == "fix"
    assert seed.base == head
    assert seed.plan_digest == digest_plan_text("the plan")
    assert seed.fence == frozenset({"tracked.py"})
    assert seed.kind is RefusalKind.OTHER
    assert seed.repair == RepairRecord()


def test_fix_seed_falls_back_when_the_merge_base_fails(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = _repo(make_git_repo, "fix-seed-fallback")

    seed = fix_seed(
        repo,
        base_branch="no-such-branch",
        plan_text=None,
        allowed_files=None,
        diagnostics="drift",
        fallback_base="f" * 40,
    )

    assert seed.base == "f" * 40
    assert seed.plan_digest is None
    assert seed.fence is None


def test_a_manifest_listing_failure_reads_malformed(
    make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(make_git_repo, "manifest-fail")
    _dirty(repo)
    ref = preserve_ref(repo)

    def _fail(_worktree: Path, _rev: str) -> tuple[str, ...]:
        raise subprocess.CalledProcessError(1, "diff")

    monkeypatch.setattr(provenance, "manifest_of", _fail)

    read = read_provenance(repo, ref)

    assert isinstance(read, MalformedProvenance)
    assert "tree" in read.why
