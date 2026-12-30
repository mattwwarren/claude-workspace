"""The Plan Soundness station's typed verdict and degraded causes (#4250)."""

from __future__ import annotations

import json
from typing import Any

from cw.codex_plan._soundness_schema import (
    PLAN_SOUNDNESS_OUTPUT_SCHEMA,
    PlanSoundnessDocument,
    parse_plan_soundness_output,
)
from cw.review_findings import ReviewerFindingsDocument


def _doc(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "reviewer_role": "Plan Soundness Reviewer",
        "status": "ok",
        "verdict": "NO_ISSUES",
        "detail": "checked the plan",
        "degraded_causes": [],
        "findings": [],
    }
    base.update(overrides)
    return base


def _nodes(node: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") == "object":
            found.append(node)
        for value in node.values():
            found.extend(_nodes(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_nodes(value))
    return found


class TestSoundnessSchema:
    def test_every_object_is_closed_and_requires_all_keys(self) -> None:
        for node in _nodes(PLAN_SOUNDNESS_OUTPUT_SCHEMA):
            assert node["additionalProperties"] is False
            assert sorted(node["required"]) == sorted(node["properties"])

    def test_verdict_and_causes_are_non_nullable(self) -> None:
        props = PLAN_SOUNDNESS_OUTPUT_SCHEMA["properties"]
        assert props["verdict"]["enum"] == ["MUST_FIX", "RISK", "NO_ISSUES"]
        assert props["verdict"]["type"] == "string"
        assert props["degraded_causes"]["type"] == "array"
        cause = PLAN_SOUNDNESS_OUTPUT_SCHEMA["$defs"]["DegradedCause"]
        assert cause["properties"]["kind"]["enum"] == [
            "missing_document",
            "other",
        ]


class TestParseSoundness:
    def test_valid_document_yields_typed_verdict_and_causes(self) -> None:
        content = json.dumps(
            _doc(
                status="degraded",
                detail="no ARCHITECTURE.md",
                degraded_causes=[
                    {"kind": "missing_document", "document": "ARCHITECTURE.md"}
                ],
            )
        )
        parsed = parse_plan_soundness_output(content)
        assert parsed is not None
        document, rejected = parsed
        assert isinstance(document, PlanSoundnessDocument)
        assert document.verdict == "NO_ISSUES"
        assert document.degraded_causes is not None
        assert [(c.kind, c.document) for c in document.degraded_causes] == [
            ("missing_document", "ARCHITECTURE.md")
        ]
        assert rejected == []

    def test_is_a_reviewer_findings_document(self) -> None:
        parsed = parse_plan_soundness_output(json.dumps(_doc()))
        assert parsed is not None
        assert isinstance(parsed[0], ReviewerFindingsDocument)

    def test_missing_or_unknown_verdict_is_none(self) -> None:
        for payload in (
            _doc(verdict=None),
            _doc(verdict="PASS"),
            _without(_doc(), "verdict"),
        ):
            parsed = parse_plan_soundness_output(json.dumps(payload))
            assert parsed is not None
            document = parsed[0]
            assert isinstance(document, PlanSoundnessDocument)
            assert document.verdict is None

    def test_malformed_causes_are_none(self) -> None:
        bad_values: list[object] = [
            "missing_document",
            ["ARCHITECTURE.md"],
            [{"kind": "guess", "document": "ARCHITECTURE.md"}],
            [{"kind": "missing_document"}],
            None,
        ]
        for value in bad_values:
            parsed = parse_plan_soundness_output(
                json.dumps(_doc(degraded_causes=value))
            )
            assert parsed is not None
            document = parsed[0]
            assert isinstance(document, PlanSoundnessDocument)
            assert document.degraded_causes is None, value

    def test_undecodable_or_non_object_content_is_none(self) -> None:
        assert parse_plan_soundness_output(None) is None
        assert parse_plan_soundness_output("{not json") is None
        assert parse_plan_soundness_output("[1, 2]") is None

    def test_invalid_finding_is_rejected_and_siblings_kept(self) -> None:
        good = {
            "severity": "SHOULD_FIX",
            "file": ".cw/plan.md",
            "line_start": None,
            "line_end": None,
            "summary": "a real finding",
            "consequence": "c",
            "suggested_fix": "f",
            "evidence": "e",
            "confidence": "HIGH",
        }
        bad = {**good, "severity": "NOT_A_SEVERITY"}
        parsed = parse_plan_soundness_output(json.dumps(_doc(findings=[good, bad])))
        assert parsed is not None
        document, rejected = parsed
        assert len(document.findings) == 1
        assert len(rejected) == 1


def _without(payload: dict[str, object], key: str) -> dict[str, object]:
    return {k: v for k, v in payload.items() if k != key}
