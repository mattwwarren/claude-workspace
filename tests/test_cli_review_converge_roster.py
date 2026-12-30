"""CLI tests for ``cw review converge roster`` (#4113, RFC 0022 R2).

Git is real: every case is a ``make_git_repo`` worktree with real commits. Round
one is recorded through the real ``record-round`` CLI with a verdict-form
payload (the only form that writes the round verdict file the roster reads) and
the real ``converge basis`` output as its ``basis``; the delta basis fed to
``roster`` is real ``converge basis`` output taken after a further commit.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.review_convergence import (
    LEDGER_RELATIVE_PATH,
    finding_identity,
    load_ledger,
    round_verdict_path,
)
from tests._review_convergence_helpers import (
    LOOP_BACKEND,
    commit_file,
    consolidated_verdict,
    enter_converge_repo,
    fresh_ledger,
    head_sha,
    invoke_converge,
    round_payload,
    stamp_dispositions,
    write_ledger,
)
from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from click.testing import Result

    from cw.review_findings import Disposition, Severity

_FLOOR = "Code Quality Reviewer"
_ARCH = "Architecture Reviewer"
_SUMMARY = "the cache is never invalidated"
_OTHER = "the retry loop never backs off"
_BASE = "b" * 40
_ANCHOR_FILE = "src/cw/foo.py"


@pytest.fixture
def repo(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    return enter_converge_repo(make_git_repo, tmp_path, monkeypatch)


def _json(result: Result) -> dict[str, object]:
    assert result.exit_code == 0, result.output
    parsed: dict[str, object] = json.loads(result.output)
    return parsed


def _write(tmp_path: Path, name: str, body: object) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _record(
    tmp_path: Path,
    name: str,
    head: str,
    *,
    accepted: Sequence[tuple[Severity, str]],
    reviewer_role: str = _ARCH,
    stamps: Mapping[str, tuple[Disposition, str]] | None = None,
) -> dict[str, object]:
    """Record a loop round at *head* through the real CLI, echoing the basis."""
    verdict = consolidated_verdict(
        accepted=accepted, reviewer_role=reviewer_role, sha=head
    )
    if stamps:
        verdict = stamp_dispositions(verdict, stamps)
    payload = round_payload("loop", LOOP_BACKEND, head, verdict=verdict)
    payload["basis"] = _json(invoke_converge("basis"))
    return _json(invoke_converge("record-round", str(_write(tmp_path, name, payload))))


def _round_one(
    repo: Path,
    tmp_path: Path,
    *,
    accepted: Sequence[tuple[Severity, str]] = (("MUST_FIX", _SUMMARY),),
    reviewer_role: str = _ARCH,
    stamps: Mapping[str, tuple[Disposition, str]] | None = None,
) -> str:
    write_ledger(repo, fresh_ledger())
    head = head_sha(repo)
    _record(
        tmp_path,
        "round-1.json",
        head,
        accepted=accepted,
        reviewer_role=reviewer_role,
        stamps=stamps,
    )
    return head


def _basis_file(tmp_path: Path) -> Path:
    basis = _json(invoke_converge("basis"))
    assert basis["mode"] == "delta", basis
    return _write(tmp_path, "basis.json", basis)


def _run_roster(path: Path, *flags: str, scope: str = "large") -> Result:
    return invoke_converge(
        "roster", str(path), "--base", _BASE, "--scope-tier", scope, *flags
    )


def _roster(tmp_path: Path, *flags: str, scope: str = "large") -> dict[str, object]:
    return _json(_run_roster(_basis_file(tmp_path), *flags, scope=scope))


def _roles(report: Mapping[str, object]) -> list[str]:
    roles = report["roster"]
    assert isinstance(roles, list)
    return [str(role) for role in roles]


def _open(report: Mapping[str, object]) -> list[dict[str, object]]:
    findings = report["open_findings"]
    assert isinstance(findings, list)
    assert all(isinstance(f, dict) for f in findings)
    return findings


def _summaries(report: Mapping[str, object]) -> list[object]:
    return [f["summary"] for f in _open(report)]


class TestRosterSelection:
    def test_open_finding_reviewer_joins_the_floor(
        self, repo: Path, tmp_path: Path
    ) -> None:
        prior = _round_one(repo, tmp_path)
        head = commit_file(repo, "README.md", "docs\n")
        report = _roster(tmp_path)
        assert report["roster"] == [_FLOOR, _ARCH]
        assert report["floor"] == _FLOOR
        assert report["categories"] == []
        assert report["prior_head"] == prior
        assert report["head"] == head
        assert report["prior_round"] == 1
        assert report["friction_lines"] == []
        [finding] = _open(report)
        assert finding["summary"] == _SUMMARY
        assert finding["severity"] == "MUST_FIX"
        assert finding["file"] == _ANCHOR_FILE
        assert finding["reviewers"] == [_ARCH]
        assert {
            "line_start",
            "line_end",
            "consequence",
            "suggested_fix",
            "evidence",
        } <= set(finding)

    def test_category_touched_reviewer_joins(self, repo: Path, tmp_path: Path) -> None:
        _round_one(repo, tmp_path, reviewer_role=_FLOOR)
        commit_file(repo, "Dockerfile", "FROM scratch\n")
        report = _roster(tmp_path)
        assert report["roster"] == [_FLOOR, "Deployment Reviewer"]
        assert report["categories"] == ["infra"]
        assert "SysAdmin Reviewer" not in _roles(report)

    def test_deferred_only_prior_round_leaves_the_floor(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(repo, tmp_path, stamps={_SUMMARY: ("deferred", "later")})
        commit_file(repo, "README.md", "docs\n")
        report = _roster(tmp_path)
        assert report["roster"] == [_FLOOR]
        assert report["open_findings"] == []

    def test_empty_delta_has_no_categories(self, repo: Path, tmp_path: Path) -> None:
        _round_one(repo, tmp_path)
        git_in(repo, "commit", "--allow-empty", "-m", "empty")
        report = _roster(tmp_path)
        assert report["categories"] == []
        assert report["roster"] == [_FLOOR, _ARCH]

    def test_rejected_and_deferred_findings_are_not_open(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(
            repo,
            tmp_path,
            accepted=(("MUST_FIX", _SUMMARY), ("SHOULD_FIX", _OTHER)),
            stamps={_SUMMARY: ("rejected", "wrong"), _OTHER: ("deferred", "later")},
        )
        commit_file(repo, "README.md", "docs\n")
        report = _roster(tmp_path)
        assert report["open_findings"] == []
        assert _ARCH not in _roles(report)

    @pytest.mark.parametrize("role", ["SysAdmin Reviewer", "Product Manager Reviewer"])
    def test_always_on_roles_join_only_through_open_findings(
        self, repo: Path, tmp_path: Path, role: str
    ) -> None:
        # A fixed finding keeps the loop open, so round two can be recorded.
        _round_one(repo, tmp_path, reviewer_role=_FLOOR)
        commit_file(repo, "src/cw/bar.py", "y = 2\n")
        absent = _roster(tmp_path, "--has-ticket-context")
        assert role not in _roles(absent)

        _record(
            tmp_path,
            "round-2.json",
            head_sha(repo),
            accepted=(("MUST_FIX", _OTHER),),
            reviewer_role=role,
        )
        commit_file(repo, "README.md", "docs\n")
        present = _roster(tmp_path, "--has-ticket-context")
        assert role in _roles(present)

    @pytest.mark.parametrize("scope", ["small", "large"])
    def test_data_safety_only_with_the_mutation_flag(
        self, repo: Path, tmp_path: Path, scope: str
    ) -> None:
        _round_one(repo, tmp_path, reviewer_role=_FLOOR)
        commit_file(repo, "src/cw/bar.py", "y = 2\n")
        without = _roster(tmp_path, scope=scope)
        assert "Data Safety Reviewer" not in _roles(without)
        with_flag = _roster(tmp_path, "--mutates-persisted-state", scope=scope)
        assert "Data Safety Reviewer" in _roles(with_flag)

    def test_small_tier_takes_no_category_reviewers(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(repo, tmp_path, reviewer_role=_FLOOR)
        commit_file(repo, "Dockerfile", "FROM scratch\n")
        assert _roster(tmp_path, scope="small")["roster"] == [_FLOOR]

    def test_large_diff_selects_from_the_large_table(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(repo, tmp_path, reviewer_role=_FLOOR)
        commit_file(repo, "Dockerfile", "FROM scratch\n")
        report = _roster(tmp_path, "--large-diff", scope="small")
        assert report["roster"] == [_FLOOR, "Deployment Reviewer"]

    def test_unknown_reviewer_name_is_friction_not_roster(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(repo, tmp_path, reviewer_role="Architecture")
        commit_file(repo, "README.md", "docs\n")
        report = _roster(tmp_path)
        assert report["roster"] == [_FLOOR]
        assert report["friction_lines"] == ["delta_open_reviewer_unknown: Architecture"]
        assert _summaries(report) == [_SUMMARY]


class TestPriorVerdictUnavailable:
    @pytest.mark.parametrize("damage", ["missing", "corrupt"])
    def test_exits_zero_with_a_friction_line(
        self, repo: Path, tmp_path: Path, damage: str
    ) -> None:
        _round_one(repo, tmp_path)
        verdict_file = round_verdict_path(repo / LEDGER_RELATIVE_PATH, 1)
        assert verdict_file.is_file()
        if damage == "missing":
            verdict_file.unlink()
        else:
            verdict_file.write_text("{garbled", encoding="utf-8")
        commit_file(repo, "Dockerfile", "FROM scratch\n")
        report = _roster(tmp_path)
        assert report["open_findings"] == []
        assert report["friction_lines"] == ["delta_prior_verdict_unavailable: round=1"]
        assert report["roster"] == [_FLOOR, "Deployment Reviewer"]


class TestRejectedInputs:
    def _assert_refused(self, result: Result) -> None:
        assert result.exit_code == 1, result.output
        assert "Traceback" not in result.output
        assert isinstance(result.exception, SystemExit)

    def test_full_basis(self, repo: Path, tmp_path: Path) -> None:
        write_ledger(repo, fresh_ledger())
        full = _json(invoke_converge("basis"))
        assert full["mode"] == "full"
        self._assert_refused(_run_roster(_write(tmp_path, "full.json", full)))

    def test_malformed_json(self, repo: Path, tmp_path: Path) -> None:
        del repo
        path = tmp_path / "bad.json"
        path.write_text("{not json", encoding="utf-8")
        self._assert_refused(_run_roster(path))

    def test_missing_head(self, repo: Path, tmp_path: Path) -> None:
        body = {"mode": "delta", "prior_head": head_sha(repo), "prior_round": 1}
        self._assert_refused(_run_roster(_write(tmp_path, "b.json", body)))

    def test_non_hex_prior_head(self, repo: Path, tmp_path: Path) -> None:
        head = head_sha(repo)
        # Git resolves an abbreviated SHA, so only the 40-hex pattern can refuse it.
        body = {
            "mode": "delta",
            "prior_head": head[:12],
            "prior_round": 1,
            "head": head,
        }
        result = _run_roster(_write(tmp_path, "b.json", body))
        self._assert_refused(result)
        assert "prior_head" in result.output

    def test_full_mode_with_delta_fields(self, repo: Path, tmp_path: Path) -> None:
        head = head_sha(repo)
        body = {"mode": "full", "prior_head": head, "prior_round": 1, "head": head}
        self._assert_refused(_run_roster(_write(tmp_path, "b.json", body)))

    def test_symbolic_head(self, repo: Path, tmp_path: Path) -> None:
        body = {
            "mode": "delta",
            "prior_head": head_sha(repo),
            "prior_round": 1,
            "head": "HEAD",
        }
        self._assert_refused(_run_roster(_write(tmp_path, "b.json", body)))

    def test_prior_round_zero(self, repo: Path, tmp_path: Path) -> None:
        head = head_sha(repo)
        body = {"mode": "delta", "prior_head": head, "prior_round": 0, "head": head}
        self._assert_refused(_run_roster(_write(tmp_path, "b.json", body)))

    def test_unresolvable_sha(self, repo: Path, tmp_path: Path) -> None:
        head = head_sha(repo)
        body = {
            "mode": "delta",
            "prior_head": "c" * 40,
            "prior_round": 1,
            "head": head,
        }
        result = _run_roster(_write(tmp_path, "b.json", body))
        self._assert_refused(result)
        assert "cannot diff" in result.output

    def test_a_missing_scope_tier_is_a_usage_error(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(repo, tmp_path)
        commit_file(repo, "README.md", "docs\n")
        result = invoke_converge("roster", str(_basis_file(tmp_path)), "--base", _BASE)
        assert result.exit_code == 2


class TestInstructionsAndEndToEnd:
    def test_instructions_name_both_ranges_and_the_rules(
        self, repo: Path, tmp_path: Path
    ) -> None:
        prior = _round_one(repo, tmp_path)
        head = commit_file(repo, "README.md", "docs\n")
        instructions = _roster(tmp_path)["instructions"]
        assert isinstance(instructions, str)
        assert f"git diff {prior}..{head}" in instructions
        assert f"git diff {_BASE}...{head}" in instructions
        assert "Reviewer-set selection (v4)" in instructions

    def test_basis_from_stdin(self, repo: Path, tmp_path: Path) -> None:
        _round_one(repo, tmp_path)
        commit_file(repo, "README.md", "docs\n")
        basis = invoke_converge("basis").output
        result = CliRunner().invoke(
            main,
            [
                "review",
                "converge",
                "roster",
                "-",
                "--base",
                _BASE,
                "--scope-tier",
                "large",
            ],
            input=basis,
        )
        assert _json(result)["roster"] == [_FLOOR, _ARCH]

    def test_end_to_end_a_fix_commit_narrows_the_roster(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _round_one(repo, tmp_path)
        commit_file(repo, "src/cw/foo.py", "fixed = True\n")
        basis = _json(invoke_converge("basis"))
        assert basis["mode"] == "delta"
        report = _json(_run_roster(_write(tmp_path, "basis.json", basis)))
        full = [
            "Code Quality Reviewer",
            "SysAdmin Reviewer",
            "Architecture Reviewer",
            "Test Reviewer",
            "Performance Reviewer",
        ]
        assert report["roster"] == [
            _FLOOR,
            _ARCH,
            "Test Reviewer",
            "Performance Reviewer",
        ]
        assert len(_roles(report)) < len(full)
        assert "SysAdmin Reviewer" not in _roles(report)

    def test_an_incomplete_fix_parks_on_the_existing_oscillation_stop(
        self, repo: Path, tmp_path: Path
    ) -> None:
        write_ledger(repo, fresh_ledger())
        first = head_sha(repo)
        one = _record(
            tmp_path, "round-1.json", first, accepted=(("MUST_FIX", _SUMMARY),)
        )
        assert one["decision"] == "continue"

        second = commit_file(repo, "src/cw/foo.py", "attempt = 1\n")
        basis_path = _basis_file(tmp_path)
        report = _json(_run_roster(basis_path))
        [still_open] = _open(report)
        assert still_open["file"] == _ANCHOR_FILE
        assert still_open["severity"] == "MUST_FIX"
        assert still_open["summary"] == _SUMMARY

        verdict = consolidated_verdict(
            accepted=[("MUST_FIX", _SUMMARY)], reviewer_role=_ARCH, sha=second
        )
        payload = round_payload("loop", LOOP_BACKEND, second, verdict=verdict)
        payload["basis"] = json.loads(basis_path.read_text(encoding="utf-8"))
        two = _json(
            invoke_converge("record-round", str(_write(tmp_path, "r2.json", payload)))
        )
        assert two["decision"] == "stop_not_converging"
        assert two["reason"] == "oscillation"
        assert two["round"] == 2
        assert two["new_accepted"] == 1
        assert two["fix_cycles_used"] == 1
        assert two["next_fix_cycle"] == 2
        assert two["history"] == [1, 1]

        stored = load_ledger(repo / LEDGER_RELATIVE_PATH)
        assert stored is not None
        assert stored.status == "stopped"
        assert stored.stop_reason == "oscillation"
        assert stored.stop_identities == [
            finding_identity("MUST_FIX", _ANCHOR_FILE, _SUMMARY)
        ]
