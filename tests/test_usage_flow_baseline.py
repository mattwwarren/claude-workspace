"""Tests for cw.usage_flow_baseline -- comparing a flow report with M0 (#4259)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cw.exceptions import CwError
from cw.models.usage import UsageStage, UsageState
from cw.usage_flow import FlowTokens
from cw.usage_flow_baseline import (
    CountFigure,
    TokenSide,
    compare_to_baseline,
    load_baseline,
)
from tests._shared.flow_builders import (
    _build,
    _plan_usage,
    flow_session,
    sentinel,
    stage_changed,
)
from tests._shared.session_seeding import _make_claude_usage, _make_usage, _tot
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models.usage import SessionUsage
    from cw.usage_flow import FlowReport
    from cw.usage_flow_baseline import FlowBaseline

_M0 = _REPO_ROOT / "docs" / "rfc-0024-m0-baseline-2026-12.json"
M0_PLANNING = FlowTokens(2771096, 434033, 18768288)
M0_ALL_STAGES = FlowTokens(6379660, 757588, 63991904)
_NOT_JSON = "content that is not valid JSON"
_NOT_OBJECT = "JSON that is not an object"
_NO_FLOW = "an object with no flow key that is not a flow object either"
_BAD_FLOW = "an object whose flow key is not a valid flow object"
_WINDOWED_REPORT = (
    b'{"schema_version": 1, "sessions": {},'
    b' "window": {"start": "2026-01-01T00:00:00+00:00",'
    b' "end": "2026-01-02T00:00:00+00:00"}}'
)


def _refusal(found: str) -> str:
    return (
        f"cannot read flow baseline: found {found}; expected the file written by"
        " `cw usage-report --flow --json`, or its flow object alone, at flow"
        " schema_version 1 or 2"
    )


def _m0_payload() -> dict[str, object]:
    payload = json.loads(_M0.read_text())
    assert isinstance(payload, dict)
    return payload


def _write(tmp_path: Path, payload: object, name: str = "b.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload))
    return path


def _accepted_report(*, usage: SessionUsage | None = None) -> FlowReport:
    """One accepted plan whose spend is *usage* (default: one codex plan turn)."""
    s = flow_session(
        "s",
        usage=usage if usage is not None else _plan_usage(1, stations=1),
        last_result=sentinel("stage_complete"),
    )
    return _build(completed=[s], dispatched=[s], events=[stage_changed()])


class TestLoad:
    def test_the_committed_m0_baseline(self) -> None:
        baseline = load_baseline(_M0)

        assert baseline.schema_version == 1
        assert baseline.window_start == "2026-12-12T14:14:30+00:00"
        assert baseline.window_end == "2026-12-13T11:44:23+00:00"
        assert baseline.planning == M0_PLANNING
        assert baseline.all_stages == M0_ALL_STAGES
        assert baseline.accepted_plans == 8
        assert baseline.regressions == 0
        assert baseline.incomplete_sessions == 0
        assert baseline.unsplit_sessions == 0

    def test_m0_sides_are_not_lower_bounds(self) -> None:
        comparison = compare_to_baseline(_accepted_report(), load_baseline(_M0))

        assert comparison.planning.baseline == TokenSide(M0_PLANNING, lower_bound=False)
        assert comparison.all_stages.baseline == TokenSide(
            M0_ALL_STAGES, lower_bound=False
        )
        assert comparison.accepted_plans.baseline == 8
        assert comparison.regressions.baseline == 0

    def test_a_v2_flow_object_loads(self, tmp_path: Path) -> None:
        payload = _m0_payload()
        payload["schema_version"] = 2

        assert load_baseline(_write(tmp_path, payload)).schema_version == 2

    def test_a_full_report_loads_its_flow_section(self, tmp_path: Path) -> None:
        flow = _m0_payload()
        flow["schema_version"] = 2
        report = {
            "schema_version": 1,
            "window": {
                "start": "2026-01-01T00:00:00+00:00",
                "end": "2026-01-02T00:00:00+00:00",
            },
            "totals": None,
            "flow": flow,
        }

        baseline = load_baseline(_write(tmp_path, report))

        assert baseline == load_baseline(_write(tmp_path, flow, "bare.json"))
        assert baseline.schema_version == 2
        assert baseline.window_start == "2026-12-12T14:14:30+00:00"

    def test_nullable_fields_may_be_null(self, tmp_path: Path) -> None:
        payload = _m0_payload()
        payload["per_accepted_plan"] = {"planning": None, "all_stages": None}
        totals = payload["totals"]
        assert isinstance(totals, dict)
        totals.update(accepted_plans=None, regressions=None)

        baseline = load_baseline(_write(tmp_path, payload))

        assert baseline.planning is None
        assert baseline.accepted_plans is None


def _drop(payload: dict[str, object], *keys: str) -> dict[str, object]:
    node: object = payload
    for key in keys[:-1]:
        assert isinstance(node, dict)
        node = node[key]
    assert isinstance(node, dict)
    del node[keys[-1]]
    return payload


class TestLoadErrors:
    def test_a_missing_file(self, tmp_path: Path) -> None:
        path = tmp_path / "secret-dir" / "nope.json"

        with pytest.raises(CwError) as exc_info:
            load_baseline(path)

        assert "secret-dir" not in str(exc_info.value)
        assert str(exc_info.value) == _refusal("a file that cannot be opened")
        assert exc_info.value.__suppress_context__ is True

    def test_bad_json(self, tmp_path: Path) -> None:
        path = tmp_path / "secret-dir.json"
        path.write_text("{not json")

        with pytest.raises(CwError) as exc_info:
            load_baseline(path)

        assert "secret-dir" not in str(exc_info.value)

    @pytest.mark.parametrize("version", [0, 3, "1", None, True, 1.0])
    def test_an_unknown_schema_version(self, tmp_path: Path, version: object) -> None:
        payload = _m0_payload()
        payload["schema_version"] = version

        with pytest.raises(CwError, match="schema_version"):
            load_baseline(_write(tmp_path, payload))

    @pytest.mark.parametrize(
        "keys",
        [
            ("window",),
            ("window", "start"),
            ("totals", "accepted_plans"),
            ("totals", "regressions"),
            ("totals", "incomplete_sessions"),
            ("totals", "unsplit_sessions"),
            ("per_accepted_plan", "planning"),
            ("per_accepted_plan", "all_stages"),
        ],
    )
    def test_a_missing_key(self, tmp_path: Path, keys: tuple[str, ...]) -> None:
        path = _write(tmp_path, _drop(_m0_payload(), *keys), "secret-dir.json")

        with pytest.raises(CwError) as exc_info:
            load_baseline(path)

        assert "secret-dir" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "start", ["private-text", "2026-12-14T11:44:23+00:00", "2026-12-01T00:00:00"]
    )
    def test_invalid_window(self, tmp_path: Path, start: str) -> None:
        payload = _m0_payload()
        window = payload["window"]
        assert isinstance(window, dict)
        window["start"] = start
        with pytest.raises(CwError) as exc_info:
            load_baseline(_write(tmp_path, payload))
        assert start not in str(exc_info.value)

    @pytest.mark.parametrize("stage", ["planning", "all_stages"])
    def test_negative_token_count(self, tmp_path: Path, stage: str) -> None:
        payload = _m0_payload()
        spend = payload["per_accepted_plan"]
        assert isinstance(spend, dict)
        spend[stage]["output_tokens"] = -1
        with pytest.raises(CwError):
            load_baseline(_write(tmp_path, payload))

    @pytest.mark.parametrize(
        ("content", "found"),
        [
            pytest.param(b"{not json", _NOT_JSON, id="bad-json"),
            pytest.param(b"[" * 100_000, _NOT_JSON, id="deeply-nested"),
            pytest.param(b"[1, 2]", _NOT_OBJECT, id="array"),
            pytest.param(b"null", _NOT_OBJECT, id="null"),
            pytest.param(b"{}", _NO_FLOW, id="empty-object"),
            pytest.param(_WINDOWED_REPORT, _NO_FLOW, id="report-without-flow"),
            pytest.param(b'{"flow": null}', _BAD_FLOW, id="null-flow"),
            pytest.param(
                b'{"flow": {"schema_version": 3}}', _BAD_FLOW, id="unknown-flow"
            ),
        ],
    )
    def test_any_other_content_says_what_was_found(
        self, tmp_path: Path, content: bytes, found: str
    ) -> None:
        path = tmp_path / "b.json"
        path.write_bytes(content)

        with pytest.raises(CwError) as exc_info:
            load_baseline(path)

        error = exc_info.value
        assert str(error) == _refusal(found)
        assert error.__context__ is None or error.__suppress_context__

    def test_a_refusal_keeps_the_path_and_values_private(self, tmp_path: Path) -> None:
        path = tmp_path / "secret-dir" / "b.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"flow": {"schema_version": "private-text"}}))

        with pytest.raises(CwError) as exc_info:
            load_baseline(path)

        assert "secret-dir" not in str(exc_info.value)
        assert "private-text" not in str(exc_info.value)
        assert exc_info.value.__suppress_context__ is True


def _baseline(tmp_path: Path, **totals: int | None) -> FlowBaseline:
    payload = _m0_payload()
    stored = payload["totals"]
    assert isinstance(stored, dict)
    stored.update(totals)
    return load_baseline(_write(tmp_path, payload))


def _minus(a: FlowTokens, b: FlowTokens) -> FlowTokens:
    return FlowTokens(
        a.uncached_input_tokens - b.uncached_input_tokens,
        a.output_tokens - b.output_tokens,
        a.cached_input_tokens - b.cached_input_tokens,
    )


class TestCompare:
    def test_delta_is_current_minus_baseline(self, tmp_path: Path) -> None:
        report = _accepted_report()
        current = report.per_accepted_plan

        comparison = compare_to_baseline(report, _baseline(tmp_path))

        assert current.planning is not None
        assert current.all_stages is not None
        assert comparison.planning.current == TokenSide(
            current.planning, lower_bound=False
        )
        assert comparison.planning.delta == _minus(current.planning, M0_PLANNING)
        assert comparison.all_stages.delta == _minus(current.all_stages, M0_ALL_STAGES)
        assert comparison.accepted_plans == CountFigure(8, 1, -7)
        assert comparison.regressions == CountFigure(0, 0, 0)
        assert comparison.baseline_schema_version == 1
        assert comparison.baseline_window_start == "2026-12-12T14:14:30+00:00"

    def test_an_unknown_side_gives_an_unknown_delta(self, tmp_path: Path) -> None:
        report = _build(completed=[flow_session("s")])

        comparison = compare_to_baseline(
            report, _baseline(tmp_path, accepted_plans=None, regressions=None)
        )

        assert comparison.planning.current is None
        assert comparison.planning.delta is None
        assert comparison.all_stages.delta is None
        assert comparison.accepted_plans == CountFigure(None, 0, None)
        assert comparison.regressions == CountFigure(None, 0, None)

    def test_an_unknown_baseline_side(self, tmp_path: Path) -> None:
        payload = _m0_payload()
        payload["per_accepted_plan"] = {"planning": None, "all_stages": None}
        baseline = load_baseline(_write(tmp_path, payload))

        comparison = compare_to_baseline(_accepted_report(), baseline)

        assert comparison.planning.baseline is None
        assert comparison.planning.current is not None
        assert comparison.planning.delta is None

    def test_an_unsplit_current_session_bounds_planning_only(
        self, tmp_path: Path
    ) -> None:
        accepted = flow_session(
            "s", usage=_plan_usage(1), last_result=sentinel("stage_complete")
        )
        claude = flow_session("c", ticket=None, usage=_make_claude_usage(_tot(9, 1)))
        report = _build(completed=[accepted, claude], dispatched=[accepted])

        comparison = compare_to_baseline(report, _baseline(tmp_path))

        assert report.totals.unsplit_sessions == 1
        assert comparison.planning.current is not None
        assert comparison.planning.current.lower_bound is True
        assert comparison.planning.delta is None
        assert comparison.all_stages.current is not None
        assert comparison.all_stages.current.lower_bound is False
        assert comparison.all_stages.delta is not None

    def test_an_incomplete_current_session_bounds_both(self, tmp_path: Path) -> None:
        partial = _make_usage(
            state=UsageState.PARTIAL,
            by_model={"m": _tot(1, 1)},
            by_stage={UsageStage.PLAN: _tot(100, 10, cached=40, turns=1)},
        )

        comparison = compare_to_baseline(
            _accepted_report(usage=partial), _baseline(tmp_path)
        )

        assert comparison.planning.current is not None
        assert comparison.planning.current.lower_bound is True
        assert comparison.all_stages.current is not None
        assert comparison.all_stages.current.lower_bound is True
        assert comparison.planning.delta is None
        assert comparison.all_stages.delta is None

    def test_an_unsplit_baseline_bounds_planning_only(self, tmp_path: Path) -> None:
        comparison = compare_to_baseline(
            _accepted_report(), _baseline(tmp_path, unsplit_sessions=1)
        )

        assert comparison.planning.baseline == TokenSide(M0_PLANNING, lower_bound=True)
        assert comparison.planning.delta is None
        assert comparison.all_stages.baseline == TokenSide(
            M0_ALL_STAGES, lower_bound=False
        )
        assert comparison.all_stages.delta is not None

    def test_an_incomplete_baseline_bounds_both(self, tmp_path: Path) -> None:
        comparison = compare_to_baseline(
            _accepted_report(), _baseline(tmp_path, incomplete_sessions=2)
        )

        assert comparison.planning.baseline == TokenSide(M0_PLANNING, lower_bound=True)
        assert comparison.all_stages.baseline == TokenSide(
            M0_ALL_STAGES, lower_bound=True
        )
        assert comparison.planning.delta is None
        assert comparison.all_stages.delta is None
