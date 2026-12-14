"""The optional-document waiver for the Plan Soundness station (#4250).

Real git repositories throughout: "confirmed missing" reads the filesystem and
``HEAD``, so a bare ``tmp_path`` would not exercise it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest

from cw.codex_plan import _soundness_waiver
from cw.codex_plan._soundness_schema import (
    DegradedCause,
    PlanSoundnessDocument,
    SoundnessVerdict,
)
from cw.codex_plan._soundness_waiver import (
    OPTIONAL_REPOSITORY_DOCUMENTS,
    waivable_documents,
)
from cw.codex_review import PLAN_REVIEWER_ROLE, PLAN_SOUNDNESS_REVIEWER_ROLE
from cw.review_findings import (
    Finding,
    RejectedFinding,
    ReviewerFindingsDocument,
    ReviewerHealthStatus,
    ReviewerRunFailure,
)
from tests._git_sandbox import git

if TYPE_CHECKING:
    from collections.abc import Callable

_ROLE = PLAN_SOUNDNESS_REVIEWER_ROLE
_MISSING = (DegradedCause(kind="missing_document", document="ARCHITECTURE.md"),)


def _doc(
    *,
    status: ReviewerHealthStatus = "degraded",
    verdict: SoundnessVerdict | None = "NO_ISSUES",
    causes: tuple[DegradedCause, ...] | None = _MISSING,
    findings: list[Finding] | None = None,
    role: str = _ROLE,
) -> PlanSoundnessDocument:
    return PlanSoundnessDocument(
        reviewer_role=role,
        status=status,
        detail="no ARCHITECTURE.md in the repository",
        verdict=verdict,
        degraded_causes=causes,
        findings=findings or [],
    )


def _finding() -> Finding:
    return Finding(
        severity="NIT",
        file=".cw/plan.md",
        summary="a nit",
        consequence="c",
        suggested_fix="f",
        evidence="e",
        confidence="HIGH",
    )


def _commit_architecture(repo: Path) -> None:
    (repo / "ARCHITECTURE.md").write_text("# Architecture\n\n## Principles\n")
    _git(repo, "add", "ARCHITECTURE.md")
    _git(repo, "commit", "-q", "-m", "add architecture")


def _git(repo: Path, *args: str) -> None:
    git(repo, *args)


class TestConfirmedMissing:
    def test_the_constant_is_pinned(self) -> None:
        assert OPTIONAL_REPOSITORY_DOCUMENTS == ("ARCHITECTURE.md",)

    def test_an_absent_untracked_document_is_waived(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("absent")
        assert waivable_documents(repo, [_doc()], [], []) == ("ARCHITECTURE.md",)

    def test_a_present_file_blocks_even_without_sections(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("present")
        (repo / "ARCHITECTURE.md").write_text("no sections here\n")
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_mode_000_file_blocks(self, make_git_repo: Callable[[str], Path]) -> None:
        repo = make_git_repo("mode000")
        path = repo / "ARCHITECTURE.md"
        path.write_text("# A\n")
        path.chmod(0)
        try:
            assert waivable_documents(repo, [_doc()], [], []) == ()
        finally:
            path.chmod(0o644)

    def test_a_directory_blocks(self, make_git_repo: Callable[[str], Path]) -> None:
        repo = make_git_repo("dir")
        (repo / "ARCHITECTURE.md").mkdir()
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_dangling_symlink_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("dangling")
        (repo / "ARCHITECTURE.md").symlink_to(repo / "nowhere.md")
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_valid_symlink_blocks(self, make_git_repo: Callable[[str], Path]) -> None:
        repo = make_git_repo("symlink")
        (repo / "real.md").write_text("# A\n")
        (repo / "ARCHITECTURE.md").symlink_to(repo / "real.md")
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_permission_error_on_lstat_blocks(
        self, make_git_repo: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("perm")
        real_lstat = Path.lstat

        denied = PermissionError("denied")

        def _deny(self: Path) -> object:
            if self.name == "ARCHITECTURE.md":
                raise denied
            return real_lstat(self)

        monkeypatch.setattr(Path, "lstat", _deny)
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_worktree_that_is_not_a_directory_blocks(self, tmp_path: Path) -> None:
        not_a_dir = tmp_path / "file.txt"
        not_a_dir.write_text("x")
        assert waivable_documents(not_a_dir, [_doc()], [], []) == ()

    def test_tracked_at_head_but_deleted_on_disk_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("tracked")
        _commit_architecture(repo)
        (repo / "ARCHITECTURE.md").unlink()
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_git_failure_blocks(
        self, make_git_repo: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("gitfail")

        failure = OSError("git failed")

        def _boom(*_args: object, **_kwargs: object) -> str:
            raise failure

        monkeypatch.setattr(_soundness_waiver, "git_output", _boom)
        assert waivable_documents(repo, [_doc()], [], []) == ()

    def test_a_git_timeout_blocks(
        self, make_git_repo: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_git_repo("gittimeout")

        def _slow(*args: object, **kwargs: object) -> str:
            raise subprocess.TimeoutExpired(
                cmd=cast("list[str]", args[0]),
                timeout=cast("float", kwargs["timeout"]),
            )

        monkeypatch.setattr(_soundness_waiver, "git_output", _slow)
        assert waivable_documents(repo, [_doc()], [], []) == ()


class TestPredicate:
    def test_a_cause_outside_the_constant_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("names")
        for name in ("CLAUDE.md", "./ARCHITECTURE.md", "docs/ARCHITECTURE.md"):
            causes = (DegradedCause(kind="missing_document", document=name),)
            assert waivable_documents(repo, [_doc(causes=causes)], [], []) == (), name

    def test_a_verdict_other_than_no_issues_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("verdict")
        for verdict in ("RISK", "MUST_FIX", None):
            assert waivable_documents(repo, [_doc(verdict=verdict)], [], []) == ()

    def test_a_status_other_than_degraded_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("status")
        for status in ("ok", "failed"):
            assert waivable_documents(repo, [_doc(status=status)], [], []) == ()

    def test_any_finding_blocks(self, make_git_repo: Callable[[str], Path]) -> None:
        repo = make_git_repo("finding")
        assert waivable_documents(repo, [_doc(findings=[_finding()])], [], []) == ()

    def test_any_rejected_item_blocks(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("rejected")
        rejected = cast("list[RejectedFinding]", [object()])
        assert waivable_documents(repo, [_doc()], [], rejected) == ()

    def test_empty_or_missing_causes_block(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("causes")
        for causes in ((), None):
            assert waivable_documents(repo, [_doc(causes=causes)], [], []) == ()

    def test_mixed_causes_block(self, make_git_repo: Callable[[str], Path]) -> None:
        repo = make_git_repo("mixed")
        causes = (*_MISSING, DegradedCause(kind="other", document="ARCHITECTURE.md"))
        assert waivable_documents(repo, [_doc(causes=causes)], [], []) == ()

    def test_a_wrong_role_blocks(self, make_git_repo: Callable[[str], Path]) -> None:
        repo = make_git_repo("role")
        assert waivable_documents(repo, [_doc(role=PLAN_REVIEWER_ROLE)], [], []) == ()

    def test_a_failure_or_two_documents_block(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("count")
        failures = cast("list[ReviewerRunFailure]", [object()])
        assert waivable_documents(repo, [_doc()], failures, []) == ()
        assert waivable_documents(repo, [_doc(), _doc()], [], []) == ()

    def test_a_plain_reviewer_document_never_waives(
        self, make_git_repo: Callable[[str], Path]
    ) -> None:
        repo = make_git_repo("plain")
        plain = ReviewerFindingsDocument(
            reviewer_role=_ROLE, status="degraded", detail="x"
        )
        assert waivable_documents(repo, [plain], [], []) == ()
