"""Tests for scripts/replay_plan_rule_bar.py (RFC 0024 P9, #4251).

Every input is synthetic: a snapshot tree, plan versions and reviewer documents
built under ``tmp_path``. Nothing here reads the private M0 corpus.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from cw.codex_plan import draft_body
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import _review as ledger_review
from cw.plan_review import (
    PLAN_CATEGORIES,
    PLAN_CHECKS,
    PLAN_KINDS,
    PLAN_RULE_LIST_VERSION,
    render_rule_list,
)
from tests._shared.git_repos import git_in
from tests._shared.guard_fences import load_guard_script_module
from tests._shared.json_walk import json_strings
from tests._shared.workflow_text import _REPO_ROOT

_SCRIPT = _REPO_ROOT / "scripts" / "replay_plan_rule_bar.py"
_mod = load_guard_script_module(_SCRIPT, "replay_plan_rule_bar")

PLAN_TEXT = (
    "<!-- plan-spec-reviewed: 2026-12-14 v2 -->\n"
    "<!-- plan-soundness-reviewed: 2026-12-14 v1 -->\n\n"
    "# Plan for ticket 101\n\nTouch the widget.\n"
)
SENTINEL_QUOTE = "SENTINEL-PRIVATE-QUOTE-ZX9"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(root: Path, skip: tuple[str, ...] = ()) -> str:
    """Write a sha256sum manifest of every file under *root*; return its digest."""
    rels = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file()
        and p.name != "MANIFEST.sha256"
        and p.relative_to(root).as_posix() not in skip
    )
    body = "".join(f"{_sha(root / rel)}  {rel}\n" for rel in rels)
    (root / "MANIFEST.sha256").write_text(body, encoding="utf-8")
    return _sha(root / "MANIFEST.sha256")


def _finding(summary: str, severity: str = "MUST_FIX") -> dict[str, Any]:
    return {
        "severity": severity,
        "file": ".cw/plan.md",
        "line_start": None,
        "line_end": None,
        "summary": summary,
        "consequence": f"consequence of {summary}",
        "suggested_fix": "fix it",
        "evidence": SENTINEL_QUOTE,
        "confidence": "HIGH",
        "escalation": None,
    }


def _session(
    sid: str, name: str, started: str, client: str, last: dict[str, Any]
) -> dict[str, Any]:
    return {
        "id": sid,
        "name": name,
        "client": client,
        "started_at": started,
        "status": "completed",
        "last_result": last,
    }


def _build_snapshot(root: Path, plan_root: Path) -> tuple[Path, Path, str, str]:
    """A three-session snapshot: one terminal, one paired pass, one out of window."""
    fp = compute_plan_draft_fingerprint(draft_body(PLAN_TEXT))
    (plan_root / "plan-versions" / "w01").mkdir(parents=True)
    (plan_root / "plan-versions" / "w01" / "plan.md").write_text(
        PLAN_TEXT, encoding="utf-8"
    )
    plan_digest = _manifest(plan_root)

    terminal_last = {
        "status": "blocked",
        "blocker": {
            "reason": "plan_unreviewable",
            "details": "- Plan Reviewer [MUST_FIX] terminal finding\n",
        },
        "plan_draft_fingerprint": fp,
    }
    paired_last = {"status": "stage_complete", "plan_draft_fingerprint": fp}
    sessions = [
        _session(
            "aaaa1111",
            "acme/auto-dev/101",
            "2026-12-13T01:00:00Z",
            "acme",
            terminal_last,
        ),
        _session(
            "bbbb2222", "acme/auto-dev/102", "2026-12-13T02:00:00Z", "acme", paired_last
        ),
        _session(
            "cccc3333", "acme/auto-dev/103", "2026-11-01T02:00:00Z", "acme", paired_last
        ),
    ]
    (root / "cw" / "sessions").mkdir(parents=True)
    (root / "cw" / "sessions.json").write_text(
        json.dumps({"sessions": sessions}), encoding="utf-8"
    )
    (root / "selection.json").write_text(
        json.dumps(
            {
                "clients": ["acme"],
                "since": "2026-12-12T00:00:00Z",
                "until": "2026-12-14T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    diag_a = root / "cw" / "sessions" / "aaaa1111" / "diagnostics"
    diag_a.mkdir(parents=True)
    early = {
        "reviewer_role": "plan",
        "status": "ok",
        "detail": "",
        "findings": [_finding("early defect")],
    }
    final = {
        "reviewer_role": "plan",
        "status": "blocked",
        "detail": "",
        "findings": [_finding("terminal defect")],
    }
    (diag_a / "plan-reviewer-document-20261213T010000000001.json").write_text(
        json.dumps(early), encoding="utf-8"
    )
    (diag_a / "plan-reviewer-document-20261213T010000000002.json").write_text(
        json.dumps(final), encoding="utf-8"
    )
    diag_b = root / "cw" / "sessions" / "bbbb2222" / "diagnostics"
    diag_b.mkdir(parents=True)
    soft = {
        "reviewer_role": "plan",
        "status": "ok",
        "detail": "",
        "findings": [_finding("soft gap", "SHOULD_FIX")],
    }
    (diag_b / "plan-reviewer-document-20261213T020000000001.json").write_text(
        json.dumps(soft), encoding="utf-8"
    )
    diag_c = root / "cw" / "sessions" / "cccc3333" / "diagnostics"
    diag_c.mkdir(parents=True)
    old = {
        "reviewer_role": "plan",
        "status": "ok",
        "detail": "",
        "findings": [_finding("out of window")],
    }
    (diag_c / "plan-reviewer-document-20261101T020000000001.json").write_text(
        json.dumps(old), encoding="utf-8"
    )
    events = root / "cw" / "events"
    events.mkdir(parents=True)
    merged = {
        "type": "pr.merged",
        "payload": {"client": "acme", "pr_number": 7, "repo": "r", "ticket_id": "102"},
    }
    (events / "inbox.jsonl").write_text(json.dumps(merged) + "\n", encoding="utf-8")
    snap_digest = _manifest(root)
    return root, plan_root / "plan-versions", snap_digest, plan_digest


@pytest.fixture
def frozen(tmp_path: Path) -> dict[str, Path | str]:
    snap, plans, snap_digest, plan_digest = _build_snapshot(
        tmp_path / "m0", tmp_path / "plan"
    )
    out = tmp_path / "priv"
    args = [
        "freeze",
        "--snapshot",
        str(snap),
        "--manifest-sha256",
        snap_digest,
        "--plan-dir",
        str(plans),
        "--plan-manifest",
        str(tmp_path / "plan" / "MANIFEST.sha256"),
        "--plan-manifest-sha256",
        plan_digest,
        "--out",
        str(out),
    ]
    assert _mod.main(args) == 0
    return {"out": out, "tmp": tmp_path}


def _fill(
    out: Path, *, material: str = "not_material", handling: str = "unknown"
) -> None:
    """Record a complete, model-labelled set: every entry filled, none human."""
    corpus = json.loads((out / "corpus.json").read_text(encoding="utf-8"))
    a = yaml.safe_load((out / "assignments.yaml").read_text(encoding="utf-8"))
    o = yaml.safe_load((out / "outcomes.yaml").read_text(encoding="utf-8"))
    for key in a["entries"]:
        a["entries"][key] |= {
            "determination": "assigned",
            "check": PLAN_CHECKS[0],
            "category": PLAN_CATEGORIES[0],
            "kind": PLAN_KINDS[0],
            "rule_id": None,
            "rule_evidence": None,
            "fit": None,
        }
    for record in corpus["findings"]:
        o["entries"][record["key"]] |= {
            "material": material,
            "handling": handling if not record["shipped_at_freeze"] else "not_handled",
            "case": None,
        }
    (out / "assignments.yaml").write_text(
        yaml.safe_dump(a, sort_keys=True), encoding="utf-8"
    )
    (out / "outcomes.yaml").write_text(
        yaml.safe_dump(o, sort_keys=True), encoding="utf-8"
    )


def _run(*args: str) -> int:
    return int(_mod.main(list(args)))


def _replay(out: Path, tmp: Path, name: str = "r") -> int:
    return _run(
        "replay",
        "--inputs",
        str(out),
        "--out-json",
        str(tmp / f"{name}.json"),
        "--out-md",
        str(tmp / f"{name}.md"),
    )


class TestFreeze:
    def test_strata_and_excluded_count(self, frozen: dict[str, Path | str]) -> None:
        corpus = json.loads(
            (Path(frozen["out"]) / "corpus.json").read_text(encoding="utf-8")
        )
        strata = {r["finding"]["summary"]: r["stratum"] for r in corpus["findings"]}
        assert strata["terminal defect"] == "terminal"
        assert strata["early defect"] == "earlier_pass"
        assert strata["soft gap"] == "earlier_pass"
        assert corpus["excluded_findings"] == 1

    def test_pairing_and_shipped_from_merge_event(
        self, frozen: dict[str, Path | str]
    ) -> None:
        corpus = json.loads(
            (Path(frozen["out"]) / "corpus.json").read_text(encoding="utf-8")
        )
        by = {r["finding"]["summary"]: r for r in corpus["findings"]}
        assert by["terminal defect"]["plan"] is not None
        assert by["early defect"]["plan"] is None
        assert by["soft gap"]["plan"] is not None
        assert by["soft gap"]["shipped_at_freeze"] is True
        assert by["terminal defect"]["shipped_at_freeze"] is False

    def test_files_are_private_and_skeletons_are_model_labelled(
        self, frozen: dict[str, Path | str]
    ) -> None:
        out = Path(frozen["out"])
        assert out.stat().st_mode & 0o777 == 0o700
        assert (out / "corpus.json").stat().st_mode & 0o777 == 0o600
        assignments = yaml.safe_load(
            (out / "assignments.yaml").read_text(encoding="utf-8")
        )
        assert all(e["assigner"] == "model" for e in assignments["entries"].values())
        assert set(assignments["entries"]) == {"f0001", "f0002"}

    def test_refuses_non_empty_out(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        assert (
            _run(
                "freeze",
                "--snapshot",
                "x",
                "--manifest-sha256",
                "0" * 64,
                "--plan-dir",
                "x",
                "--plan-manifest",
                "x",
                "--plan-manifest-sha256",
                "0" * 64,
                "--out",
                str(out),
            )
            == 2
        )

    def test_refuses_out_under_repo_root(self, tmp_path: Path) -> None:
        bad = _REPO_ROOT / "docs" / "not-a-private-dir"
        assert (
            _run(
                "freeze",
                "--snapshot",
                str(tmp_path),
                "--manifest-sha256",
                "0" * 64,
                "--plan-dir",
                str(tmp_path),
                "--plan-manifest",
                str(tmp_path),
                "--plan-manifest-sha256",
                "0" * 64,
                "--out",
                str(bad),
            )
            == 2
        )
        assert not bad.exists()

    def test_refuses_snapshot_manifest_mismatch(self, tmp_path: Path) -> None:
        snap, plans, _snap_digest, plan_digest = _build_snapshot(
            tmp_path / "m0", tmp_path / "plan"
        )
        assert (
            _run(
                "freeze",
                "--snapshot",
                str(snap),
                "--manifest-sha256",
                "f" * 64,
                "--plan-dir",
                str(plans),
                "--plan-manifest",
                str(tmp_path / "plan" / "MANIFEST.sha256"),
                "--plan-manifest-sha256",
                plan_digest,
                "--out",
                str(tmp_path / "x"),
            )
            == 2
        )

    def test_refuses_unlisted_plan_file(self, tmp_path: Path) -> None:
        snap, plans, snap_digest, _ = _build_snapshot(
            tmp_path / "m0", tmp_path / "plan"
        )
        plan_digest = _manifest(tmp_path / "plan")
        (plans / "w01" / "stray.md").write_text("not listed", encoding="utf-8")
        assert (
            _run(
                "freeze",
                "--snapshot",
                str(snap),
                "--manifest-sha256",
                snap_digest,
                "--plan-dir",
                str(plans),
                "--plan-manifest",
                str(tmp_path / "plan" / "MANIFEST.sha256"),
                "--plan-manifest-sha256",
                plan_digest,
                "--out",
                str(tmp_path / "x"),
            )
            == 2
        )

    def test_terminal_cross_check_refuses_mismatch(self, tmp_path: Path) -> None:
        snap, plans, snap_digest, plan_digest = _build_snapshot(
            tmp_path / "m0", tmp_path / "plan"
        )
        path = snap / "cw" / "sessions.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sessions"][0]["last_result"]["blocker"]["details"] = (
            "no MUST_FIX lines here\n"
        )
        path.write_text(json.dumps(data), encoding="utf-8")
        snap_digest = _manifest(snap)
        assert (
            _run(
                "freeze",
                "--snapshot",
                str(snap),
                "--manifest-sha256",
                snap_digest,
                "--plan-dir",
                str(plans),
                "--plan-manifest",
                str(tmp_path / "plan" / "MANIFEST.sha256"),
                "--plan-manifest-sha256",
                plan_digest,
                "--out",
                str(tmp_path / "x"),
            )
            == 2
        )

    def test_two_freezes_are_byte_identical(self, tmp_path: Path) -> None:
        snap, plans, snap_digest, plan_digest = _build_snapshot(
            tmp_path / "m0", tmp_path / "plan"
        )
        args = [
            "--snapshot",
            str(snap),
            "--manifest-sha256",
            snap_digest,
            "--plan-dir",
            str(plans),
            "--plan-manifest",
            str(tmp_path / "plan" / "MANIFEST.sha256"),
            "--plan-manifest-sha256",
            plan_digest,
        ]
        assert _run("freeze", *args, "--out", str(tmp_path / "a")) == 0
        assert _run("freeze", *args, "--out", str(tmp_path / "b")) == 0
        assert (tmp_path / "a" / "corpus.json").read_bytes() == (
            tmp_path / "b" / "corpus.json"
        ).read_bytes()


class TestValidate:
    def test_unfilled_entries_exit_one(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        assert _replay(Path(frozen["out"]), tmp_path) == 1

    def test_missing_assigner_is_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        a = yaml.safe_load((out / "assignments.yaml").read_text(encoding="utf-8"))
        del a["entries"]["f0001"]["assigner"]
        (out / "assignments.yaml").write_text(yaml.safe_dump(a), encoding="utf-8")
        assert _replay(out, tmp_path) == 2

    @pytest.mark.parametrize("rule_id", ["not-a-rule", None, "missing"])
    def test_unknown_or_null_rule_id_is_normalized_and_downgraded(
        self, frozen: dict[str, Path | str], tmp_path: Path, rule_id: object
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        a = yaml.safe_load((out / "assignments.yaml").read_text(encoding="utf-8"))
        invalid: dict[str, Any] = {
            # Citation findings are exempt from the bar, so use another category.
            "category": "Other",
            "rule_evidence": "stale evidence beside an invalid id",
            "fit": "real",
        }
        if rule_id == "missing":
            del a["entries"]["f0001"]["rule_id"]
        else:
            invalid["rule_id"] = rule_id
        a["entries"]["f0001"] |= invalid
        (out / "assignments.yaml").write_text(yaml.safe_dump(a), encoding="utf-8")
        assert _replay(out, tmp_path) == 0
        report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
        assert (
            report["strata"]["earlier_pass"]["scored"]["verdicts"]["would_downgrade"]
            == 1
        )
        reason = "unknown" if rule_id == "not-a-rule" else "missing"
        assert report["strata"]["earlier_pass"]["scored"]["reasons"][reason] == 1

    def test_non_string_rule_id_is_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        a = yaml.safe_load((out / "assignments.yaml").read_text(encoding="utf-8"))
        a["entries"]["f0001"]["rule_id"] = 5
        (out / "assignments.yaml").write_text(yaml.safe_dump(a), encoding="utf-8")
        assert _replay(out, tmp_path) == 2

    def test_manifest_must_list_corpus(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _manifest(out, skip=("corpus.json",))
        assert _replay(out, tmp_path) == 2

    def test_unquoted_check_is_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        text = (out / "assignments.yaml").read_text(encoding="utf-8")
        (out / "assignments.yaml").write_text(
            text.replace(f"check: '{PLAN_CHECKS[0]}'", f"check: {PLAN_CHECKS[0]}"),
            encoding="utf-8",
        )
        assert _replay(out, tmp_path) == 2

    def test_verified_without_evidence_is_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        o = yaml.safe_load((out / "outcomes.yaml").read_text(encoding="utf-8"))
        o["entries"]["f0002"] |= {"handling": "verified", "evidence": None}
        (out / "outcomes.yaml").write_text(yaml.safe_dump(o), encoding="utf-8")
        assert _replay(out, tmp_path) == 2

    def test_base_ref_key_is_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        o = yaml.safe_load((out / "outcomes.yaml").read_text(encoding="utf-8"))
        o["entries"]["f0002"] |= {
            "handling": "verified",
            "evidence": {
                "repo": "/x",
                "commit": "a" * 40,
                "code_path": "a",
                "test_path": "b",
                "base_ref": "main",
            },
        }
        (out / "outcomes.yaml").write_text(yaml.safe_dump(o), encoding="utf-8")
        assert _replay(out, tmp_path) == 2

    def test_short_commit_is_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        o = yaml.safe_load((out / "outcomes.yaml").read_text(encoding="utf-8"))
        o["entries"]["f0002"] |= {
            "handling": "verified",
            "evidence": {
                "repo": "/x",
                "commit": "abc1234",
                "code_path": "a",
                "test_path": "b",
            },
        }
        (out / "outcomes.yaml").write_text(yaml.safe_dump(o), encoding="utf-8")
        assert _replay(out, tmp_path) == 2

    def test_tampered_corpus_is_refused(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        (out / "corpus.json").write_text("{}\n", encoding="utf-8")
        assert _replay(out, tmp_path) == 2


class TestReplay:
    def test_all_model_set_closes_gate_with_missing_canonical(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out, material="material", handling="unknown")
        assert _replay(out, tmp_path) == 0
        report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
        assert report["basis"] == "model"
        assert report["experiment"] is True
        assert report["schema_version"] == 2
        assert report["canonical"]["status"] == "missing"
        assert report["canonical"]["attested_sample_size"] == 0
        assert report["gate"]["ready"] is False
        assert "canonical_set_missing" in report["gate"]["blocking"]
        assert "material_obligation_unverified" in report["gate"]["blocking"]
        assert "named_case_missing" in report["gate"]["blocking"]


class TestReplayFixtures:
    def test_scenarios_keep_expected_verdicts_and_obligation_handling(self) -> None:
        fixture = yaml.safe_load(
            (_REPO_ROOT / "tests/fixtures/plan_rule_replay.yaml").read_text(
                encoding="utf-8"
            )
        )
        for scenario in fixture["scenarios"]:
            assignment = {
                "determination": "assigned",
                "check": scenario["check"],
                "category": "Other",
                "kind": "gap",
                "rule_id": scenario["rule_id"],
                "rule_evidence": scenario["evidence"],
            }
            shared = _finding(scenario["label"])
            if "before" in scenario:
                before = _mod._verdict(
                    "MUST_FIX", shared, assignment, scenario["plan_v1"]
                )[:2]
                after = _mod._verdict(
                    "MUST_FIX", shared, assignment, scenario["plan_v2"]
                )[:2]
                assert before == tuple(scenario["before"])
                assert after == tuple(scenario["after"])
                if "obligation" in scenario:
                    obligation = after[0] in ("would_downgrade", "unknown")
                    assert obligation is scenario["obligation"]
                    assert (
                        obligation
                        and scenario["material"] in ("material", "unknown")
                        and scenario["handling"] != "verified"
                    ) is scenario["flagged"]
                continue
            verdict, reason, _rule = _mod._verdict(
                "MUST_FIX",
                shared,
                assignment,
                scenario["plan_v2"],
            )
            assert (verdict, reason) == tuple(scenario["after"])
            assert scenario["case"] in _mod.CASE_LABELS
            obligation = verdict in ("would_downgrade", "unknown")
            assert obligation is scenario["obligation"]
            row = _mod.Row(
                stratum="earlier_pass",
                doc_phase="final",
                severity="MUST_FIX",
                plan=None,
                shipped=True,
                verdict=verdict,
                reason=reason,
                rule_id=scenario["rule_id"],
                fit=None,
                case=scenario["case"],
                material=scenario["material"],
                handling=scenario["handling"],
                origin="downgrade" if obligation else None,
                evidence_unresolved=False,
            )
            assert row.flagged is scenario["flagged"]
            assert dataclasses.replace(row, shipped=False).flagged is False


class TestEvidenceResolution:
    def test_evidence_resolves_and_fails_closed(self, tmp_path: Path) -> None:
        repo = tmp_path / "evidence"
        repo.mkdir()
        git_in(repo, "init", "-b", "main")
        git_in(repo, "config", "user.email", "test@example.invalid")
        git_in(repo, "config", "user.name", "Test")
        (repo / "code.py").write_text("pass\n", encoding="utf-8")
        (repo / "test_code.py").write_text("assert True\n", encoding="utf-8")
        git_in(repo, "add", "code.py", "test_code.py")
        git_in(repo, "commit", "-m", "handling")
        commit = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "update-ref", "refs/remotes/origin/main", commit)
        git_in(
            repo,
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
        )
        evidence = {
            "repo": str(repo),
            "commit": commit,
            "code_path": "code.py",
            "test_path": "test_code.py",
        }
        assert _mod._evidence_resolves(evidence)
        assert not _mod._evidence_resolves(evidence | {"test_path": "missing.py"})
        git_in(repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        assert not _mod._evidence_resolves(evidence)

    def test_side_branch_commit_is_not_verified(self, tmp_path: Path) -> None:
        repo = tmp_path / "side"
        repo.mkdir()
        git_in(repo, "init", "-b", "main")
        git_in(repo, "config", "user.email", "test@example.invalid")
        git_in(repo, "config", "user.name", "Test")
        git_in(repo, "commit", "--allow-empty", "-m", "base")
        base = git_in(repo, "rev-parse", "HEAD")
        git_in(repo, "update-ref", "refs/remotes/origin/main", base)
        git_in(
            repo,
            "symbolic-ref",
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
        )
        git_in(repo, "checkout", "-b", "side")
        (repo / "code.py").write_text("pass\n", encoding="utf-8")
        (repo / "test_code.py").write_text("assert True\n", encoding="utf-8")
        git_in(repo, "add", "code.py", "test_code.py")
        git_in(repo, "commit", "-m", "side handling")
        evidence = {
            "repo": str(repo),
            "commit": git_in(repo, "rev-parse", "HEAD"),
            "code_path": "code.py",
            "test_path": "test_code.py",
        }
        assert not _mod._evidence_resolves(evidence)

    def test_markdown_carries_basis_and_caveat(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _replay(out, tmp_path)
        md = (tmp_path / "r.md").read_text(encoding="utf-8")
        assert "Canonical set: missing. The gate is closed for this reason." in md
        assert "lower bound" in md
        assert "basis: `model`" in md

    def test_check_passes_on_fresh_report_and_drifts_on_edit(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _replay(out, tmp_path)
        report = str(tmp_path / "r.json")
        assert _run("check", "--inputs", str(out), "--report", report) == 0
        a = yaml.safe_load((out / "assignments.yaml").read_text(encoding="utf-8"))
        a["entries"]["f0001"]["note"] = "edited after the report"
        (out / "assignments.yaml").write_text(yaml.safe_dump(a), encoding="utf-8")
        assert _run("check", "--inputs", str(out), "--report", report) == 1


class TestDeterminismAndPrivacy:
    def test_replay_is_byte_identical(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _replay(out, tmp_path, "one")
        _replay(out, tmp_path, "two")
        assert (tmp_path / "one.json").read_bytes() == (
            tmp_path / "two.json"
        ).read_bytes()
        assert (tmp_path / "one.md").read_bytes() == (tmp_path / "two.md").read_bytes()

    def test_committed_outputs_hold_no_finding_text(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _replay(out, tmp_path)
        report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
        md = (tmp_path / "r.md").read_text(encoding="utf-8")
        assert SENTINEL_QUOTE not in md
        assert SENTINEL_QUOTE not in json.dumps(report)
        for text in json_strings(report):
            assert text in _allowed_vocabulary() or _is_hex64(text), text


def _allowed_vocabulary() -> set[str]:
    base: set[str] = {
        "terminal",
        "earlier_pass",
        "downgrade",
        "original",
        "model",
        "human",
        "mixed",
        "missing",
        "incomplete",
        "complete",
        "verified",
        "not_handled",
        "unknown",
        "deferred",
        "sampled",
        "flagged_shipped",
        "attested_sample_minimum",
        "attested_sample_size",
        "material",
        "not_material",
        "kept",
        "would_downgrade",
        "not_remapped",
        "ok",
        "wrong_check",
        "no_evidence",
        "exempt_citation",
        "not_must_fix",
        "real",
        "spurious",
        "earlier",
        "final",
        "shipped",
        "unshipped",
        "paired",
        "total",
        "flagged",
        "findings",
        "must_fix",
        "should_fix",
        "plan_version",
        "pass",
        "shipped_at_freeze",
        "scored",
        "basis",
        "verdicts",
        "reasons",
        "matches",
        "rule_ids",
        "obligations",
        "cases",
        "label",
        "handling",
        "evidence_unresolved",
        "canonical",
        "status",
        "assignments_required",
        "assignments_human",
        "outcomes_required",
        "outcomes_human",
        "gate",
        "ready",
        "blocking",
        "schema_version",
        "rule_list_version",
        "rule_list_sha256",
        "m0_manifest_sha256",
        "plan_manifest_sha256",
        "inputs_manifest_sha256",
        "assignments_sha256",
        "outcomes_sha256",
        "experiment",
        "excluded_findings",
        "strata",
        "unavailable",
        "media_type_grammar",
        "warm_index_after_eviction",
        "stranded_lease_after_failed_admission",
        "canonical_set_missing",
        "canonical_set_incomplete",
        "material_obligation_unverified",
        "named_case_missing",
        "fit",
        "rule",
        "none",
        "true",
        "false",
    }
    return base


def _is_hex64(text: str) -> bool:
    return len(text) == 64 and all(c in "0123456789abcdef" for c in text)


_COMMITTED_JSON = _REPO_ROOT / "docs" / "rfc-0024-p9-replay-2026-12.json"
_COMMITTED_MD = _REPO_ROOT / "docs" / "rfc-0024-p9-replay-2026-12.md"


class TestCommittedReport:
    """Pins the report committed from the private run. Reads only repo files."""

    @pytest.fixture
    def report(self) -> dict[str, Any]:
        return json.loads(_COMMITTED_JSON.read_text(encoding="utf-8"))

    def test_render_equals_committed_markdown(self, report: dict[str, Any]) -> None:
        assert _mod.render_md(report) == _COMMITTED_MD.read_text(encoding="utf-8")

    def test_stratum_counts_and_excluded(self, report: dict[str, Any]) -> None:
        terminal = report["strata"]["terminal"]["findings"]
        other = report["strata"]["earlier_pass"]["findings"]
        assert terminal == 89
        assert other == 279
        assert terminal + other + report["excluded_findings"] == 381
        assert report["strata"]["terminal"]["plan_version"]["paired"] == 27
        assert report["strata"]["earlier_pass"]["plan_version"]["paired"] == 41
        assert report["strata"]["terminal"]["shipped_at_freeze"]["shipped"] == 27
        assert report["strata"]["earlier_pass"]["shipped_at_freeze"]["shipped"] == 87

    def test_basis_and_canonical_set_are_model_and_missing(
        self, report: dict[str, Any]
    ) -> None:
        assert report["basis"] == "model"
        assert report["experiment"] is True
        assert report["canonical"]["status"] == "missing"
        assert report["canonical"]["assignments_human"] == 0
        assert report["canonical"]["outcomes_human"] == 0
        assert report["schema_version"] == 1
        assert "attested_sample_size" not in report["canonical"]
        assert "flagged_shipped" not in report["obligations"]

    def test_gate_is_closed_with_consistent_codes(self, report: dict[str, Any]) -> None:
        gate = report["gate"]
        assert gate["ready"] is False
        assert "canonical_set_missing" in gate["blocking"]
        assert "material_obligation_unverified" in gate["blocking"]
        assert "named_case_missing" not in gate["blocking"]
        assert all(c["findings"] > 0 for c in report["cases"])

    def test_committed_strings_are_closed_vocabulary_or_digests(
        self, report: dict[str, Any]
    ) -> None:
        allowed = _allowed_vocabulary() | set(_mod.PLAN_RULES)
        for text in json_strings(report):
            assert text in allowed or _is_hex64(text), text


def _activation_refusals(active: bool, gate: dict[str, Any]) -> list[str]:
    """What stops the rule bar from being on: the gate's blockers, or not ready."""
    if not active:
        return []
    refusals = list(gate["blocking"])
    if not gate["ready"]:
        refusals.append("gate_not_ready")
    return refusals


class TestActivationRefusal:
    @pytest.mark.parametrize(
        ("active", "gate", "expected"),
        [
            (False, {"ready": False, "blocking": ["canonical_set_missing"]}, []),
            (
                True,
                {"ready": False, "blocking": ["material_obligation_unverified"]},
                ["material_obligation_unverified", "gate_not_ready"],
            ),
            (
                True,
                {"ready": False, "blocking": ["canonical_set_missing"]},
                ["canonical_set_missing", "gate_not_ready"],
            ),
            (True, {"ready": False, "blocking": []}, ["gate_not_ready"]),
            (True, {"ready": True, "blocking": []}, []),
        ],
    )
    def test_activation_refusal_names_each_blocker(
        self, active: bool, gate: dict[str, Any], expected: list[str]
    ) -> None:
        assert _activation_refusals(active, gate) == expected

    def test_the_rule_bar_is_not_active_while_the_replay_gate_is_closed(
        self,
    ) -> None:
        """R3: the shipped constant may not outrun the committed report's gate."""
        gate = json.loads(_COMMITTED_JSON.read_text(encoding="utf-8"))["gate"]
        assert _activation_refusals(ledger_review.RULE_BAR_ACTIVE, gate) == []
        assert _activation_refusals(True, gate)

    def test_committed_report_predates_the_current_rule_list(self) -> None:
        """R8: stale until #4400 regenerates the report and updates this test."""
        report = json.loads(_COMMITTED_JSON.read_text(encoding="utf-8"))
        assert report["rule_list_version"] == 1
        assert PLAN_RULE_LIST_VERSION == 2
        current = hashlib.sha256(render_rule_list("codex").encode("utf-8")).hexdigest()
        assert report["rule_list_sha256"] != current
