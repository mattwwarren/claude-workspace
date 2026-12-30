"""Tests for the schema 2 replay rules (RFC 0024 P10, #4257).

They cover ``.claude/scripts/replay_rule_bar_gate.py`` as
``scripts/replay_plan_rule_bar.py`` drives it: shipped-only flagging, deferral
to a named ticket and the human-attested sample. Every input is synthetic and
sits under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_replay_plan_rule_bar import (
    _fill,
    _manifest,
    _replay,
    _run,
    frozen,
)

__all__ = ["frozen"]

ATTESTER = "ATTESTER-SENTINEL-QW7"
TICKET_STATES = ("open", "completed", "not_planned", "duplicate", "missing")
HANDLED_STATES = ("open", "completed")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _attest(out: Path, **overrides: object) -> Path:
    """Write a valid ``attestation.yaml`` bound to the current file digests."""
    document: dict[str, object] = {
        "schema_version": 2,
        "inputs_manifest_sha256": _digest(out / "MANIFEST.sha256"),
        "assignments_sha256": _digest(out / "assignments.yaml"),
        "outcomes_sha256": _digest(out / "outcomes.yaml"),
        "minimum_sample_size": 2,
        "sample_size": 2,
        "sampled_ids": ["f0001", "f0002"],
        "attester": ATTESTER,
    }
    document.update(overrides)
    path = out / "attestation.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _report(tmp: Path, name: str = "r") -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((tmp / f"{name}.json").read_text("utf-8"))
    return loaded


def _soft_gap_key(out: Path) -> str:
    corpus = json.loads((out / "corpus.json").read_text(encoding="utf-8"))
    (key,) = [
        r["key"] for r in corpus["findings"] if r["finding"]["summary"] == "soft gap"
    ]
    return str(key)


def _edit_outcome(out: Path, key: str, **fields: object) -> None:
    doc = yaml.safe_load((out / "outcomes.yaml").read_text(encoding="utf-8"))
    doc["entries"][key] |= fields
    (out / "outcomes.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")


def _label_human(out: Path, *, every_entry: bool) -> None:
    """Relabel the assignments human; with *every_entry*, the outcomes too."""
    path = out / "assignments.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for entry in doc["entries"].values():
        entry["assigner"] = "human"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    if every_entry:
        path = out / "outcomes.yaml"
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for entry in doc["entries"].values():
            entry["assigner"] = "human"
        path.write_text(yaml.safe_dump(doc), encoding="utf-8")


def _make_downgrades(out: Path) -> None:
    """Make every MUST_FIX a rule downgrade (a Citation finding is exempt)."""
    path = out / "assignments.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    for entry in doc["entries"].values():
        entry["category"] = "Other"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")


def _ticket(number: object = 4400, state: object = "open") -> dict[str, object]:
    return {"ticket": {"number": number, "state": state}}


class TestOlderRuleList:
    def test_a_corpus_from_the_older_rule_list_is_refused(
        self,
        frozen: dict[str, Path | str],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        corpus = json.loads((out / "corpus.json").read_text(encoding="utf-8"))
        corpus["rule_list_version"] = 1
        (out / "corpus.json").write_text(json.dumps(corpus), encoding="utf-8")
        _manifest(out, skip=("assignments.yaml", "outcomes.yaml"))
        assert _replay(out, tmp_path) == 2
        assert "rule-list drift" in capsys.readouterr().err


class TestShippedOnlyFlagging:
    def test_only_a_finding_on_a_shipped_ticket_is_flagged(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out, material="material")
        _make_downgrades(out)
        assert _replay(out, tmp_path) == 0
        obligations = _report(tmp_path)["obligations"]
        assert obligations["downgrade"]["total"] == 2
        assert obligations["original"]["flagged"] == 1
        assert obligations["downgrade"]["flagged"] == 0
        assert obligations["flagged_shipped"] == 1


class TestDeferral:
    @pytest.mark.parametrize("state", TICKET_STATES)
    def test_a_deferral_is_handled_only_on_a_live_or_finished_ticket(
        self, frozen: dict[str, Path | str], tmp_path: Path, state: str
    ) -> None:
        out = Path(frozen["out"])
        _fill(out, material="material")
        _edit_outcome(
            out, _soft_gap_key(out), handling="deferred", evidence=_ticket(state=state)
        )
        assert _replay(out, tmp_path) == 0
        report = _report(tmp_path)
        original = report["obligations"]["original"]
        assert original["handling"]["deferred"] == 1
        assert original["handling"]["verified"] == 0
        blocking = report["gate"]["blocking"]
        if state in HANDLED_STATES:
            assert report["obligations"]["flagged_shipped"] == 0
            assert "material_obligation_unverified" not in blocking
        else:
            assert report["obligations"]["flagged_shipped"] == 1
            assert "material_obligation_unverified" in blocking

    @pytest.mark.parametrize(
        "fields",
        [
            {"handling": "deferred", "evidence": None},
            {"handling": "deferred", "evidence": {}},
            {"handling": "deferred", "evidence": {"ticket": {"state": "open"}}},
            {"handling": "deferred", "evidence": {"ticket": {"number": 4400}}},
            {"handling": "deferred", "evidence": _ticket(number=0)},
            {"handling": "deferred", "evidence": _ticket(number=True)},
            {"handling": "deferred", "evidence": _ticket(number="4400")},
            {"handling": "deferred", "evidence": _ticket(state="closed")},
            {"handling": "deferred", "evidence": _ticket(state=None)},
            {"handling": "deferred", "evidence": {"ticket": 4400}},
            {"handling": "deferred", "evidence": _ticket() | {"extra": 1}},
            {
                "handling": "deferred",
                "evidence": {
                    "ticket": {"number": 4400, "state": "open", "url": "x"},
                },
            },
            {"handling": "verified", "evidence": _ticket()},
        ],
    )
    def test_a_malformed_deferral_is_an_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path, fields: dict[str, Any]
    ) -> None:
        out = Path(frozen["out"])
        _fill(out, material="material")
        _edit_outcome(out, _soft_gap_key(out), **fields)
        assert _replay(out, tmp_path) == 2

    def test_a_ticket_problem_names_the_valid_states(
        self,
        frozen: dict[str, Path | str],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        out = Path(frozen["out"])
        _fill(out, material="material")
        _edit_outcome(
            out, _soft_gap_key(out), handling="deferred", evidence=_ticket(state="x")
        )
        assert _replay(out, tmp_path) == 2
        assert "state in open, completed, not_planned, duplicate, missing" in (
            capsys.readouterr().err
        )


class TestAttestation:
    def test_without_an_attestation_the_set_is_missing(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        assert _replay(out, tmp_path) == 0
        report = _report(tmp_path)
        assert report["canonical"]["status"] == "missing"
        assert report["canonical"]["attested_sample_minimum"] == 0
        assert report["canonical"]["attested_sample_size"] == 0
        assert "canonical_set_missing" in report["gate"]["blocking"]

    def test_a_sample_at_the_minimum_completes_the_set_without_naming_anyone(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _attest(out)
        assert _replay(out, tmp_path) == 0
        report = _report(tmp_path)
        assert report["canonical"]["status"] == "sampled"
        assert report["canonical"]["attested_sample_minimum"] == 2
        assert report["canonical"]["attested_sample_size"] == 2
        blocking = report["gate"]["blocking"]
        assert "canonical_set_missing" not in blocking
        assert "canonical_set_incomplete" not in blocking
        text = (tmp_path / "r.json").read_text("utf-8")
        markdown = (tmp_path / "r.md").read_text("utf-8")
        for rendered in (text, markdown):
            assert ATTESTER not in rendered
            assert "f0001" not in rendered
            assert "f0002" not in rendered
        assert "Canonical set: complete by attested sample." in markdown

    def test_a_sample_below_the_minimum_leaves_the_set_missing(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _attest(out, minimum_sample_size=3)
        assert _replay(out, tmp_path) == 0
        canonical = _report(tmp_path)["canonical"]
        assert canonical["status"] == "missing"
        assert canonical["attested_sample_minimum"] == 3
        assert canonical["attested_sample_size"] == 2

    def test_some_human_labels_plus_a_sample_are_sampled(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _label_human(out, every_entry=False)
        _attest(out)
        assert _replay(out, tmp_path) == 0
        assert _report(tmp_path)["canonical"]["status"] == "sampled"

    def test_some_human_labels_without_a_sample_are_incomplete(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _label_human(out, every_entry=False)
        assert _replay(out, tmp_path) == 0
        assert _report(tmp_path)["canonical"]["status"] == "incomplete"

    def test_an_all_human_set_is_complete_even_with_a_sample(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _label_human(out, every_entry=True)
        _attest(out)
        assert _replay(out, tmp_path) == 0
        assert _report(tmp_path)["canonical"]["status"] == "complete"

    @pytest.mark.parametrize(
        "overrides",
        [
            {"extra_key": 1},
            {"schema_version": 1},
            {"inputs_manifest_sha256": "0" * 64},
            {"assignments_sha256": "0" * 64},
            {"outcomes_sha256": "0" * 64},
            {"sample_size": 1},
            {"sample_size": True},
            {"sampled_ids": ["f0001", "f0001"], "sample_size": 2},
            {"sampled_ids": ["f0001", "f9999"]},
            {"sampled_ids": "f0001"},
            {"attester": ""},
            {"attester": 5},
            {"minimum_sample_size": 0},
            {"minimum_sample_size": True},
        ],
    )
    def test_a_bad_attestation_is_an_input_error(
        self,
        frozen: dict[str, Path | str],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        overrides: dict[str, object],
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _attest(out, **overrides)
        assert _replay(out, tmp_path) == 2
        assert "attestation.yaml: " in capsys.readouterr().err

    @pytest.mark.parametrize("body", ["a: [", "- a\n- b\n"])
    def test_an_unreadable_attestation_is_an_input_error(
        self, frozen: dict[str, Path | str], tmp_path: Path, body: str
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        (out / "attestation.yaml").write_text(body, encoding="utf-8")
        assert _replay(out, tmp_path) == 2

    def test_an_edit_after_attesting_is_refused(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        _attest(out)
        doc = yaml.safe_load((out / "assignments.yaml").read_text(encoding="utf-8"))
        doc["entries"]["f0001"]["note"] = "edited after attesting"
        (out / "assignments.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
        assert _replay(out, tmp_path) == 2


class TestDriftAndRender:
    def test_check_drifts_once_the_attestation_is_removed(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out)
        attestation = _attest(out)
        assert _replay(out, tmp_path) == 0
        report = str(tmp_path / "r.json")
        assert _run("check", "--inputs", str(out), "--report", report) == 0
        attestation.unlink()
        assert _run("check", "--inputs", str(out), "--report", report) == 1

    def test_markdown_carries_the_new_lines(
        self, frozen: dict[str, Path | str], tmp_path: Path
    ) -> None:
        out = Path(frozen["out"])
        _fill(out, material="material")
        _edit_outcome(out, _soft_gap_key(out), handling="deferred", evidence=_ticket())
        _attest(out)
        assert _replay(out, tmp_path) == 0
        markdown = (tmp_path / "r.md").read_text("utf-8")
        assert (
            "- Attested sample: 2 entries, recorded minimum 2 (basis: `model`)"
            in markdown
        )
        assert "Deferred to a named ticket: downgrade 0, original 1" in markdown
        assert "Flagged on shipped tickets, both origins: 0" in markdown
        assert "`shipped_at_freeze` is ticket-level" in markdown
