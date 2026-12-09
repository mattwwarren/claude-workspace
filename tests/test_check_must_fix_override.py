"""Tests for .claude/scripts/check_must_fix_override.py (#2205).

The script is stdlib-only (it runs inside client worktrees where ``cw`` may not
be importable), so it is loaded by path through the shared conftest helpers.
Verdict fixtures are rendered by production's ``render_review_verdict_envelope``
via ``write_review_verdict_envelope``, so they have the real on-disk shape.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from cw import review_debt
from cw.models import MustFixOverride
from cw.models.orchestrator_config.constants import CODEX_BACKEND
from cw.review_convergence import LEDGER_RELATIVE_PATH, LEDGER_STATUS_CONVERGED
from tests._review_convergence_helpers import confirmed_ledger, write_ledger
from tests._shared.git_repos import git_in
from tests._shared.guard_fences import load_guard_script_module, run_guard_script_cli
from tests._shared.review_builders import _make_finding, write_review_verdict_envelope

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.review_convergence import ConvergenceLedger
    from cw.review_findings import Finding

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "check_must_fix_override.py"
_mod = load_guard_script_module(_SCRIPT, "check_must_fix_override")

_TICKET = "GEN-2205"
_SHA = "0123456789abcdef0123456789abcdef01234567"
_NEWER_SHA = "89abcdef0123456789abcdef0123456789abcdef"


def _findings() -> list[Finding]:
    return [
        _make_finding(file="src/a.py", summary="Bug at line 12"),
        _make_finding(file="src/b.py", summary="Leaks 3 handles"),
    ]


def _override(
    *,
    reviewed_sha: str = _SHA,
    finding_ids: list[tuple[str, str]] | None = None,
) -> dict[str, object]:
    ids = (
        finding_ids
        if finding_ids is not None
        else [("src/a.py", "bug"), ("src/b.py", "leaks N handles")]
    )
    return MustFixOverride(
        actor="octocat",
        reason="false positive; follow-up #77",
        reviewed_sha=reviewed_sha,
        finding_ids=ids,
        recorded_at=datetime(2026, 9, 25, tzinfo=UTC),
    ).model_dump(mode="json")


def _setup(
    tmp_path: Path,
    *,
    must_fix: list[Finding] | None = None,
    override: dict[str, object] | None = None,
    context_ticket: str = _TICKET,
    verdict_ticket: str = _TICKET,
    write_verdict: bool = True,
    write_context: bool = True,
    reviewed_sha: str = _SHA,
    worktree: Path | None = None,
) -> tuple[Path, Path]:
    if worktree is None:
        worktree = tmp_path / "wt"
    worktree.mkdir(exist_ok=True)
    verdict = worktree / ".claude" / "review-verdict.json"
    if write_verdict:
        verdict = write_review_verdict_envelope(
            worktree,
            ticket_id=verdict_ticket,
            reviewed_sha=reviewed_sha,
            must_fix=_findings() if must_fix is None else must_fix,
        )
    context = worktree / ".claude" / "cw-context.json"
    if write_context:
        context.parent.mkdir(parents=True, exist_ok=True)
        context.write_text(
            json.dumps(
                {
                    "ticket_id": context_ticket,
                    "queue_metadata": {"must_fix_override": override},
                }
            ),
            encoding="utf-8",
        )
    return verdict, context


def _run(
    verdict: Path, context: Path, head: str = _SHA
) -> subprocess.CompletedProcess[str]:
    return run_guard_script_cli(
        _SCRIPT,
        ["--verdict", str(verdict), "--context", str(context), "--head", head],
    )


def _verdict_of(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    parsed: dict[str, object] = json.loads(result.stdout)
    return parsed


def test_script_declares_cw_script_version_header() -> None:
    lines = _SCRIPT.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "#!/usr/bin/env python3"
    assert lines[1] == "# cw-script-version: 1"


@pytest.mark.parametrize(
    ("file", "summary"),
    [
        ("src/a.py", "Bug at line 12"),
        ("src/a.py", "Bug   at lines 3-9 in `Foo.bar`"),
        ("src/b.py", "Leaks 3 handles:42"),
        ("src/c.py", "  Mixed CASE and 12 digits 345  "),
        ("N/A", "No diff anchor"),
    ],
)
def test_fingerprint_matches_cw_review_debt(file: str, summary: str) -> None:
    """The inline copy must stay byte-identical to the source of truth."""
    assert _mod.fingerprint_v1(file, summary) == review_debt.fingerprint_v1(
        file, summary
    )


def test_fingerprint_regexes_match_cw_review_debt() -> None:
    assert _mod._WHITESPACE_RE.pattern == review_debt._WHITESPACE_RE.pattern
    assert _mod._POSITION_RE.pattern == review_debt._POSITION_RE.pattern
    assert _mod._DIGIT_RUN_RE.pattern == review_debt._DIGIT_RUN_RE.pattern
    assert _mod._DIGIT_PLACEHOLDER == review_debt._DIGIT_PLACEHOLDER
    assert _mod._NO_ANCHOR_FILE == review_debt._NO_ANCHOR_FILE


def test_clean_verdict_is_clean(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, must_fix=[])
    result = _run(verdict, context)
    assert result.returncode == 0, result.stderr
    out = _verdict_of(result)
    assert out["status"] == "clean"
    assert out["findings"] == []


def test_absent_verdict_is_clean(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, write_verdict=False)
    result = _run(verdict, context)
    assert result.returncode == 0, result.stderr
    assert _verdict_of(result)["status"] == "clean"


def test_absent_verdict_stays_clean_for_a_confirm_park_override(
    tmp_path: Path,
) -> None:
    # #3042: a review_confirm_must_fix park writes no .claude/review-verdict.json,
    # so finalize never evaluates its stamped pairs, an unanchored one included.
    override = _override(
        finding_ids=[
            ("N/A", "operator must rotate the deploy key"),
            ("src/a.py", "bug"),
        ]
    )
    verdict, context = _setup(tmp_path, write_verdict=False, override=override)
    result = _run(verdict, context)
    assert result.returncode == 0, result.stderr
    out = _verdict_of(result)
    assert out["status"] == "clean"
    assert "no review verdict" in str(out["detail"])


def test_blocked_detail_names_the_regress_requeue(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path)
    result = _run(verdict, context)
    assert result.returncode == 1
    assert "--stage impl --regress" in str(_verdict_of(result)["detail"])


def test_blocking_verdict_without_override_blocks(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path)
    result = _run(verdict, context)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert out["override"] is None
    assert out["reviewed_sha"] == _SHA
    assert out["findings"] == [
        {
            "file": "src/a.py",
            "summary": "Bug at line 12",
            "fingerprint": ["src/a.py", "bug"],
        },
        {
            "file": "src/b.py",
            "summary": "Leaks 3 handles",
            "fingerprint": ["src/b.py", "leaks N handles"],
        },
    ]
    assert "--override-must-fix" in str(out["detail"])


def test_matching_override_is_overridden(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, override=_override())
    result = _run(verdict, context)
    assert result.returncode == 0, result.stderr
    out = _verdict_of(result)
    assert out["status"] == "overridden"
    assert out["override"] == _override()


def test_override_for_an_older_review_round_is_stale(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, override=_override(reviewed_sha=_NEWER_SHA))
    result = _run(verdict, context)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert "stale override" in str(out["detail"])


def test_head_moved_past_reviewed_sha_blocks(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, override=_override())
    result = _run(verdict, context, head=_NEWER_SHA)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert "HEAD" in str(out["detail"])


def test_override_missing_a_live_finding_blocks(tmp_path: Path) -> None:
    verdict, context = _setup(
        tmp_path, override=_override(finding_ids=[("src/a.py", "bug")])
    )
    result = _run(verdict, context)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert "leaks N handles" in str(out["detail"])


def test_unfingerprintable_live_finding_blocks(tmp_path: Path) -> None:
    must_fix = [*_findings(), _make_finding(file="N/A", summary="Missing ticket")]
    verdict, context = _setup(tmp_path, must_fix=must_fix, override=_override())
    result = _run(verdict, context)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert "Missing ticket" in str(out["detail"])


def test_foreign_verdict_is_not_authoritative(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, verdict_ticket="GEN-9999")
    result = _run(verdict, context)
    assert result.returncode == 0, result.stderr
    out = _verdict_of(result)
    assert out["status"] == "clean"
    assert "GEN-9999" in str(out["detail"])


def test_missing_context_blocks_a_blocking_verdict(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, write_context=False)
    result = _run(verdict, context)
    assert result.returncode == 1
    assert _verdict_of(result)["status"] == "blocked"


def test_malformed_context_blocks_a_blocking_verdict(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, override=_override())
    context.write_text("{not json", encoding="utf-8")
    result = _run(verdict, context)
    assert result.returncode == 1
    assert _verdict_of(result)["status"] == "blocked"


def test_missing_context_leaves_a_clean_verdict_clean(tmp_path: Path) -> None:
    verdict, context = _setup(tmp_path, must_fix=[], write_context=False)
    result = _run(verdict, context)
    assert result.returncode == 0, result.stderr
    assert _verdict_of(result)["status"] == "clean"


@pytest.mark.parametrize(
    "override",
    [
        {"reviewed_sha": _SHA},
        {"reviewed_sha": 7, "finding_ids": []},
        {"reviewed_sha": _SHA, "finding_ids": [["only-one"]]},
        {"reviewed_sha": _SHA, "finding_ids": "src/a.py"},
        "not-a-dict",
    ],
    ids=["no_ids", "sha_not_str", "short_pair", "ids_not_list", "not_dict"],
)
def test_malformed_override_blocks(tmp_path: Path, override: object) -> None:
    verdict, context = _setup(tmp_path)
    context.write_text(
        json.dumps(
            {"ticket_id": _TICKET, "queue_metadata": {"must_fix_override": override}}
        ),
        encoding="utf-8",
    )
    result = _run(verdict, context)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert "malformed" in str(out["detail"])


@pytest.mark.parametrize(
    "body",
    [
        "{not json",
        "[]",
        json.dumps({"ticket_id": _TICKET}),
        json.dumps({"ticket_id": _TICKET, "verdict": {"blocking": True}}),
        json.dumps(
            {
                "ticket_id": _TICKET,
                "verdict": {"blocking": True, "must_fix": [{}], "reviewed_sha": _SHA},
            }
        ),
    ],
    ids=["not_json", "not_object", "no_verdict", "partial_verdict", "bad_finding"],
)
def test_unreadable_verdict_fails_closed(tmp_path: Path, body: str) -> None:
    verdict, context = _setup(tmp_path, override=_override())
    verdict.write_text(body, encoding="utf-8")
    result = _run(verdict, context)
    assert result.returncode == 1
    out = _verdict_of(result)
    assert out["status"] == "blocked"
    assert "verdict" in str(out["detail"])


def test_missing_required_argument_is_a_usage_error(tmp_path: Path) -> None:
    result = run_guard_script_cli(_SCRIPT, ["--verdict", str(tmp_path / "v.json")])
    assert result.returncode == 2


# --- #4187: a converged non-codex clean-mode ledger supersedes a stale verdict ---

_LEDGER_JSON = Path(".cw") / "review-convergence.json"


@dataclass(frozen=True)
class _Repo:
    """A real repo: R0 <- A <- B <- C on main, and U branching off R0 (not A)."""

    worktree: Path
    r0: str
    a: str
    b: str
    c: str
    u: str


def _superseded_repo(
    make_git_repo: Callable[..., Path],
) -> _Repo:
    worktree = make_git_repo("wt")
    r0 = git_in(worktree, "rev-parse", "HEAD")
    shas: list[str] = []
    for message in ("a", "b", "c"):
        git_in(worktree, "commit", "--allow-empty", "-m", message)
        shas.append(git_in(worktree, "rev-parse", "HEAD"))
    git_in(worktree, "checkout", "-q", "-b", "other", r0)
    git_in(worktree, "commit", "--allow-empty", "-m", "u")
    u = git_in(worktree, "rev-parse", "HEAD")
    git_in(worktree, "checkout", "-q", "main")
    return _Repo(worktree, r0, shas[0], shas[1], shas[2], u)


def _converged(repo: _Repo, **update: object) -> ConvergenceLedger:
    """A converged claude-native ledger at B, with *update* applied unvalidated."""
    ledger = confirmed_ledger(
        sha=repo.b, loop_backend="claude-native", ticket_id=_TICKET
    )
    return ledger.model_copy(update=update) if update else ledger


def _check(
    tmp_path: Path,
    repo: _Repo,
    head: str,
    *,
    ledger: ConvergenceLedger | None = None,
    must_fix: list[Finding] | None = None,
    override: dict[str, object] | None = None,
) -> dict[str, object]:
    """Run the gate for a verdict at A (a codex review), HEAD at *head*."""
    verdict, context = _setup(
        tmp_path,
        worktree=repo.worktree,
        reviewed_sha=repo.a,
        must_fix=must_fix,
        override=override,
    )
    if ledger is not None:
        write_ledger(repo.worktree, ledger)
    return _mod.check_must_fix_override(verdict, context, head)


def _blocked_detail(tmp_path: Path, repo: _Repo) -> str:
    """D0: the detail a blocking verdict with no ledger and no override gets."""
    out = _check(tmp_path, repo, repo.b)
    assert out["status"] == "blocked"
    return str(out["detail"])


def test_superseded_codex_verdict_is_clean_naming_ledger_head(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    repo = _superseded_repo(make_git_repo)
    out = _check(tmp_path, repo, repo.b, ledger=_converged(repo))
    assert out["status"] == "clean"
    assert out["reviewed_sha"] == repo.a
    detail = str(out["detail"])
    assert repo.b in detail
    assert "superseded" in detail
    assert "claude-native" in detail


def test_superseded_cli_exits_zero(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    repo = _superseded_repo(make_git_repo)
    verdict, context = _setup(tmp_path, worktree=repo.worktree, reviewed_sha=repo.a)
    write_ledger(repo.worktree, _converged(repo))
    result = _run(verdict, context, head=repo.b)
    assert result.returncode == 0, result.stderr
    assert _verdict_of(result)["status"] == "clean"


def test_superseded_wins_over_unanchored_finding_and_stale_override(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    repo = _superseded_repo(make_git_repo)
    must_fix = [*_findings(), _make_finding(file="N/A", summary="Missing ticket")]
    out = _check(
        tmp_path,
        repo,
        repo.b,
        ledger=_converged(repo),
        must_fix=must_fix,
        override=_override(reviewed_sha=_NEWER_SHA),
    )
    assert out["status"] == "clean"
    assert "superseded" in str(out["detail"])


def test_superseded_matches_head_case_insensitively(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    repo = _superseded_repo(make_git_repo)
    ledger = _converged(repo, last_clean_sha=repo.b.upper())
    out = _check(tmp_path, repo, repo.b, ledger=ledger)
    assert out["status"] == "clean"


def test_no_ledger_blocks_with_the_baseline_detail(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    repo = _superseded_repo(make_git_repo)
    detail = _blocked_detail(tmp_path, repo)
    assert "no operator override" in detail


def _sha_case(name: str) -> Callable[[_Repo], tuple[dict[str, object], str]]:
    """Map a case name to ``(ledger update, head)`` over the shared repo."""

    def build(repo: _Repo) -> tuple[dict[str, object], str]:
        cases: dict[str, tuple[dict[str, object], str]] = {
            "codex_loop": ({"loop_backend": "codex"}, repo.b),
            "in_progress": ({"status": "in_progress"}, repo.b),
            "awaiting_confirm": ({"status": "awaiting_confirm"}, repo.b),
            "stopped": ({"status": "stopped"}, repo.b),
            "same_sha_as_verdict": ({"last_clean_sha": repo.a}, repo.a),
            "ancestor_of_verdict": ({"last_clean_sha": repo.r0}, repo.r0),
            "unrelated_branch": ({"last_clean_sha": repo.u}, repo.u),
            "head_diverged": ({}, repo.a),
            "head_past_ledger": ({}, repo.c),
            "abbreviated_sha": ({"last_clean_sha": repo.b[:12]}, repo.b),
            "foreign_ticket": ({"ticket_id": "GEN-9999"}, repo.b),
            "sha_null": ({"last_clean_sha": None}, repo.b),
            "sha_option_injection": ({"last_clean_sha": "--upload-pack=x"}, repo.b),
            "sha_too_short": ({"last_clean_sha": "abc"}, "abc"),
            # a ref name git would resolve to C, a descendant of the verdict's A
            "ref_name_not_sha": ({"last_clean_sha": "main"}, "main"),
        }
        return cases[name]

    return build


@pytest.mark.parametrize(
    "case",
    [
        "codex_loop",
        "in_progress",
        "awaiting_confirm",
        "stopped",
        "same_sha_as_verdict",
        "ancestor_of_verdict",
        "unrelated_branch",
        "head_diverged",
        "head_past_ledger",
        "abbreviated_sha",
        "foreign_ticket",
        "sha_null",
        "sha_option_injection",
        "sha_too_short",
        "ref_name_not_sha",
    ],
)
def test_unsatisfied_supersession_blocks_exactly_as_today(
    tmp_path: Path, make_git_repo: Callable[..., Path], case: str
) -> None:
    repo = _superseded_repo(make_git_repo)
    baseline = _blocked_detail(tmp_path, repo)
    update, head = _sha_case(case)(repo)
    out = _check(tmp_path, repo, head, ledger=_converged(repo, **update))
    assert out["status"] == "blocked"
    assert out["detail"] == baseline


def _write_raw_ledger(repo: _Repo, text: str) -> None:
    path = repo.worktree / _LEDGER_JSON
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ledger_doc(repo: _Repo, **update: object) -> dict[str, object]:
    doc: dict[str, object] = json.loads(_converged(repo).model_dump_json())
    doc.update(update)
    return doc


@pytest.mark.parametrize(
    "variant",
    ["not_json", "not_object", "loop_backend_int", "ticket_int", "status_missing"],
)
def test_unusable_ledger_blocks_exactly_as_today(
    tmp_path: Path, make_git_repo: Callable[..., Path], variant: str
) -> None:
    repo = _superseded_repo(make_git_repo)
    baseline = _blocked_detail(tmp_path, repo)
    docs: dict[str, str] = {
        "not_json": "{not json",
        "not_object": "[]",
        "loop_backend_int": json.dumps(_ledger_doc(repo, loop_backend=7)),
        "ticket_int": json.dumps(_ledger_doc(repo, ticket_id=7)),
        "status_missing": json.dumps(
            {k: v for k, v in _ledger_doc(repo).items() if k != "status"}
        ),
    }
    _write_raw_ledger(repo, docs[variant])
    verdict, context = _setup(tmp_path, worktree=repo.worktree, reviewed_sha=repo.a)
    out = _mod.check_must_fix_override(verdict, context, repo.b)
    assert out["status"] == "blocked"
    assert out["detail"] == baseline


def test_directory_at_the_ledger_path_blocks_exactly_as_today(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    repo = _superseded_repo(make_git_repo)
    baseline = _blocked_detail(tmp_path, repo)
    (repo.worktree / _LEDGER_JSON).mkdir(parents=True)
    verdict, context = _setup(tmp_path, worktree=repo.worktree, reviewed_sha=repo.a)
    out = _mod.check_must_fix_override(verdict, context, repo.b)
    assert out["status"] == "blocked"
    assert out["detail"] == baseline


def test_non_git_directory_blocks_exactly_as_today(tmp_path: Path) -> None:
    """``git merge-base`` exits 128 outside a repository: fail closed."""
    plain = tmp_path / "plain"
    plain.mkdir()
    verdict, context = _setup(tmp_path, worktree=plain)
    baseline = _mod.check_must_fix_override(verdict, context, _NEWER_SHA)
    write_ledger(
        plain,
        confirmed_ledger(
            sha=_NEWER_SHA, loop_backend="claude-native", ticket_id=_TICKET
        ),
    )
    out = _mod.check_must_fix_override(verdict, context, _NEWER_SHA)
    assert baseline["status"] == "blocked"
    assert out == baseline


@pytest.mark.parametrize(
    "failure",
    [OSError("git missing"), subprocess.TimeoutExpired(cmd="git", timeout=1)],
    ids=["oserror", "timeout"],
)
def test_git_launch_failure_blocks_exactly_as_today(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    repo = _superseded_repo(make_git_repo)
    baseline = _blocked_detail(tmp_path, repo)
    verdict, context = _setup(tmp_path, worktree=repo.worktree, reviewed_sha=repo.a)
    write_ledger(repo.worktree, _converged(repo))

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise failure

    monkeypatch.setattr(_mod.subprocess, "run", _boom)
    out = _mod.check_must_fix_override(verdict, context, repo.b)
    assert out["status"] == "blocked"
    assert out["detail"] == baseline


def test_ledger_literals_match_cw() -> None:
    """The inline copies must stay equal to the source-of-truth constants."""
    assert _mod._LEDGER_CONVERGED == LEDGER_STATUS_CONVERGED
    assert _mod._VERDICT_WRITER_BACKEND == CODEX_BACKEND
    assert _mod._LEDGER_RELATIVE_PATH == LEDGER_RELATIVE_PATH
