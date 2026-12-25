"""Pin the RFC 0026 A5 conformance re-audit: the report and its JSON twin (#4449).

The twin extends the S4 schema, so the S4 ``structural_problems`` applies to it
unchanged. ``release_problems`` adds what a re-audit claims on top: how each row
moved against the S4 baseline, one failing test per 2.0 ADR, the anti-pattern
scan of the milestone diff, the D-1 to D-5 trace, and a verdict that follows
from them. Both read the twins alone. The S4 ``live_problems`` is run by hand at
the audited commit, never here: a snapshot must not fail a later PR.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest
from scripts.probe_harness_audit import scan_private

from tests._shared.json_walk import json_strings
from tests._shared.workflow_text import _REPO_ROOT
from tests.test_rfc_0026_conformance_audit_docs import (
    _AUDIT_JSON as _BASELINE_JSON,
)
from tests.test_rfc_0026_conformance_audit_docs import (
    _BLOCKS,
    _ROW_ID_RE,
    _SHA_RE,
    _not_law_numbers,
    _private_parts,
    _row_adr,
    _section,
    structural_problems,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_RELEASE_JSON = _REPO_ROOT / "docs" / "rfc-0026-a5-conformance-audit-2026-12.json"
_RELEASE_MD = _REPO_ROOT / "docs" / "rfc-0026-a5-conformance-audit-2026-12.md"
_ROADMAP_MD = _REPO_ROOT / "docs" / "roadmap-2.0.md"

_MILESTONE_BASE = "cff72ebe078c5d59f86a65ec1a9087aeccb65827"
_RANK = {"gap": 0, "untested": 1, "conforms": 2}
_RELEASE_ADRS = (26, 27, 28)
_DECISIONS = ["D-1", "D-2", "D-3", "D-4", "D-5"]
_FAIL = "fail"
_OK_WITH_GAPS = "pass-with-accepted-gaps"
_OK = "pass"

_ENTRY_KEYS = {
    "adr_tests": {
        "adr",
        "invariant",
        "node",
        "mutation",
        "before",
        "after",
        "gap_row",
    },
    "antipattern_checks": {
        "item",
        "command",
        "hits",
        "dispositions",
        "result",
        "reason",
    },
    "decision_trace": {"decision", "clauses"},
    "defects_rechecked": {"issue", "pr", "sha", "tests", "reverted", "result"},
    "live_evidence_not_run": {"doc", "cell", "ticket", "status"},
    "open_blocking_gaps": {
        "ticket",
        "rows",
        "why_blocks",
        "closing",
        "accepted_by_operator",
    },
}
_ENTRY_VALUES = {
    ("antipattern_checks", "result"): {"clear", "violation", "not_applicable"},
    ("defects_rechecked", "result"): {"held", "not_held"},
    ("live_evidence_not_run", "status"): {"untested", "partial"},
}
_CLAUSE_STATUSES = {"proven", "partial", "unproven"}


# --- The release rules, over the twin and its baseline ---


def _expected_change(row: dict[str, Any], base: dict[str, Any] | None) -> str:
    """Label how *row* moved against its S4 row."""
    if base is None or (base["verdict"] is None and row["applies"]):
        return "new"
    if base["verdict"] is None:
        return "unchanged"
    if not row["applies"]:
        return "dropped"
    step = _RANK[row["verdict"]] - _RANK[base["verdict"]]
    if step == 0:
        return "unchanged"
    return "fixed" if step > 0 else "regressed"


def _change_problems(twin: dict[str, Any], baseline: dict[str, Any]) -> Iterator[str]:
    base_rows = {row["id"]: row for row in baseline["rows"]}
    for row_id in sorted(set(base_rows) - {row["id"] for row in twin["rows"]}):
        yield f"{row_id}: baseline row is missing"
    for row in twin["rows"]:
        base = base_rows.get(row["id"])
        if row["baseline_verdict"] != (base["verdict"] if base else None):
            yield f"{row['id']}: baseline_verdict differs from S4"
        expected = _expected_change(row, base)
        if row["change"] != expected:
            yield f"{row['id']}: change is {row['change']}, expected {expected}"
        if not isinstance(row["law_changed"], bool):
            yield f"{row['id']}: law_changed is not a bool"


def _shape_problems(twin: dict[str, Any]) -> Iterator[str]:
    if not _SHA_RE.fullmatch(twin["baseline_commit"]):
        yield "baseline_commit is not a 40-hex sha"
    for key, fields in _ENTRY_KEYS.items():
        for index, entry in enumerate(twin[key]):
            if set(entry) != fields:
                yield f"{key}[{index}]: fields differ"
    for (key, field), allowed in _ENTRY_VALUES.items():
        for index, entry in enumerate(twin[key]):
            if entry.get(field) not in allowed:
                yield f"{key}[{index}]: {field} outside the vocabulary"


def _adr_test_problems(twin: dict[str, Any]) -> Iterator[str]:
    """Each entry is a test that failed under its mutation, or a named open row."""
    rows = {row["id"]: row for row in twin["rows"]}
    present = {entry["adr"] for entry in twin["adr_tests"]}
    for number in _RELEASE_ADRS:
        if number not in present:
            yield f"ADR-{number:04d}: no adr_tests entry"
    for index, entry in enumerate(twin["adr_tests"]):
        label = f"adr_tests[{index}]"
        shown = [entry[key] for key in ("node", "mutation", "before", "after")]
        if entry["gap_row"] is None:
            if not all(shown):
                yield f"{label}: neither a full mutation record nor a gap row"
            elif entry["before"]["failed"] or not entry["before"]["passed"]:
                yield f"{label}: the test did not pass before the mutation"
            elif not entry["after"]["failed"]:
                yield f"{label}: the test did not fail under the mutation"
            continue
        if any(shown):
            yield f"{label}: both a mutation record and a gap row"
        row = rows.get(entry["gap_row"])
        if row is None or _row_adr(row) != entry["adr"] or row["verdict"] == "conforms":
            yield f"{label}: gap_row is not an open row of that ADR"


def _antipattern_problems(twin: dict[str, Any]) -> Iterator[str]:
    items = Counter(check["item"] for check in twin["antipattern_checks"])
    if items != Counter(twin["architecture"]["s8_items"]):
        yield "antipattern_checks do not match the §8 items one to one"
    for check in twin["antipattern_checks"]:
        label = f"§8.{check['item']}"
        if check["result"] == "not_applicable":
            if not check["reason"]:
                yield f"{label}: not_applicable with no reason"
            continue
        if not check["command"] or check["hits"] is None:
            yield f"{label}: a result with no command or hit count"
        if check["hits"] and not check["dispositions"]:
            yield f"{label}: hits with no disposition"


def _trace_problems(twin: dict[str, Any]) -> Iterator[str]:
    if [entry["decision"] for entry in twin["decision_trace"]] != _DECISIONS:
        yield "decision_trace is not D-1 to D-5"
    for entry in twin["decision_trace"]:
        if not entry["clauses"]:
            yield f"{entry['decision']}: no clause"
        for clause in entry["clauses"]:
            if clause["status"] not in _CLAUSE_STATUSES:
                yield f"{entry['decision']}: clause status outside the vocabulary"
            if clause["status"] != "unproven" and not clause["evidence"]:
                yield f"{entry['decision']}: a clause above unproven has no evidence"


def _defect_problems(twin: dict[str, Any]) -> Iterator[str]:
    for defect in twin["defects_rechecked"]:
        if not defect["tests"] or not defect["reverted"]:
            yield f"#{defect['issue']}: re-checked with no test or no reverted change"


def _blocking_problems(twin: dict[str, Any]) -> Iterator[str]:
    wanted: dict[int, set[str]] = {}
    for row in twin["rows"]:
        if row["gap"] and row["gap"]["class"] == _BLOCKS:
            wanted.setdefault(row["gap"]["ticket"], set()).add(row["id"])
    found = {gap["ticket"]: set(gap["rows"]) for gap in twin["open_blocking_gaps"]}
    if found != wanted:
        yield "open_blocking_gaps differ from the blocks-2.0 rows"
    for gap in twin["open_blocking_gaps"]:
        if not gap["why_blocks"] or not gap["closing"]:
            yield f"#{gap['ticket']}: blocking gap with no reason or no way to close it"


def fail_triggers(twin: dict[str, Any]) -> list[str]:
    """Return the conditions that force ``fail``, in the order the rule lists them."""
    pinned = {
        entry["adr"]
        for entry in twin["adr_tests"]
        if entry["after"] and entry["after"]["failed"]
    }
    clauses = [c for entry in twin["decision_trace"] for c in entry["clauses"]]
    checks = {
        "regressed row": any(row["change"] == "regressed" for row in twin["rows"]),
        "unaccepted blocking gap": any(
            not gap["accepted_by_operator"] for gap in twin["open_blocking_gaps"]
        ),
        "decision not proven": any(c["status"] != "proven" for c in clauses),
        "ADR with no failing test": bool(set(_RELEASE_ADRS) - pinned),
        "anti-pattern violation": any(
            check["result"] == "violation" for check in twin["antipattern_checks"]
        ),
    }
    return [name for name, hit in checks.items() if hit]


def expected_verdict(twin: dict[str, Any]) -> str:
    if fail_triggers(twin):
        return _FAIL
    return _OK_WITH_GAPS if twin["open_blocking_gaps"] else _OK


def _verdict_rule_problems(twin: dict[str, Any]) -> Iterator[str]:
    expected = expected_verdict(twin)
    if twin["verdict"] != expected:
        yield f"verdict is {twin['verdict']}, expected {expected}"


def release_problems(twin: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Return one string per re-audit rule the twin breaks."""
    shape = list(_shape_problems(twin))
    if shape:
        return shape
    checks = (
        _adr_test_problems,
        _antipattern_problems,
        _trace_problems,
        _defect_problems,
        _blocking_problems,
        _verdict_rule_problems,
    )
    return [
        *_change_problems(twin, baseline),
        *(problem for check in checks for problem in check(twin)),
    ]


# --- The rules, against a small twin ---


def _row(
    row_id: str, verdict: str | None, baseline: str | None, change: str
) -> dict[str, Any]:
    return {
        "id": row_id,
        "applies": verdict is not None,
        "verdict": verdict,
        "gap": None,
        "baseline_verdict": baseline,
        "change": change,
        "law_changed": False,
    }


def _adr_test(adr: int) -> dict[str, Any]:
    return {
        "adr": adr,
        "invariant": None,
        "node": "tests/test_seam.py::test_seam",
        "mutation": "dropped the seam",
        "before": {"passed": 1, "failed": 0},
        "after": {"passed": 0, "failed": 1},
        "gap_row": None,
    }


def _check(item: int, result: str) -> dict[str, Any]:
    return {
        "item": item,
        "command": "git diff",
        "hits": 1,
        "dispositions": [{"sites": "src/seam.py", "note": "read"}],
        "result": result,
        "reason": None,
    }


def _baseline() -> dict[str, Any]:
    verdicts = {
        "ADR-0000": "conforms",
        "ADR-0001": "untested",
        "ADR-0002": "gap",
        "S7.1": None,
        "S7.2": None,
    }
    return {
        "rows": [
            {"id": row_id, "verdict": verdict} for row_id, verdict in verdicts.items()
        ]
    }


def _passing_twin() -> dict[str, Any]:
    """Return a twin whose verdict is ``pass`` and which breaks no rule."""
    clause = {"text": "one", "evidence": ["a test"], "status": "proven"}
    return {
        "baseline_commit": "b" * 40,
        "verdict": _OK,
        "architecture": {"s8_items": [1, 2]},
        "rows": [
            _row("ADR-0000", "conforms", "conforms", "unchanged"),
            _row("ADR-0001", "conforms", "untested", "fixed"),
            _row("ADR-0002", "gap", "gap", "unchanged")
            | {"gap": {"class": "follow-up", "ticket": 5}},
            _row("S7.1", None, None, "unchanged"),
            _row("S7.2", "conforms", None, "new"),
            _row("ADR-0028.3", "untested", None, "new"),
        ],
        "adr_tests": [
            *(_adr_test(number) for number in _RELEASE_ADRS),
            _adr_test(28)
            | dict.fromkeys(("node", "mutation", "before", "after"))
            | {"invariant": 3, "gap_row": "ADR-0028.3"},
        ],
        "antipattern_checks": [
            _check(1, "clear"),
            _check(2, "not_applicable")
            | {"command": None, "hits": None, "dispositions": [], "reason": "process"},
        ],
        "decision_trace": [
            {"decision": name, "clauses": [dict(clause)]} for name in _DECISIONS
        ],
        "defects_rechecked": [
            {
                "issue": 1,
                "pr": 2,
                "sha": "c" * 40,
                "tests": ["tests/test_seam.py::test_seam"],
                "reverted": "the fix",
                "result": "held",
            }
        ],
        "live_evidence_not_run": [
            {"doc": "docs/a.md", "cell": "x", "ticket": None, "status": "untested"}
        ],
        "open_blocking_gaps": [],
    }


def _by_id(twin: dict[str, Any], row_id: str) -> dict[str, Any]:
    row: dict[str, Any] = next(r for r in twin["rows"] if r["id"] == row_id)
    return row


def _block(twin: dict[str, Any], *, accepted: bool) -> None:
    """Make ADR-0002 a blocking gap, recorded and accepted or not."""
    _by_id(twin, "ADR-0002")["gap"] = {"class": _BLOCKS, "ticket": 5}
    twin["open_blocking_gaps"] = [
        {
            "ticket": 5,
            "rows": ["ADR-0002"],
            "why_blocks": "a stop is lost",
            "closing": "a fix",
            "accepted_by_operator": accepted,
        }
    ]


type _Mutation = Callable[[dict[str, Any]], object]


def _set(row_id: str, **fields: object) -> _Mutation:
    return lambda twin: _by_id(twin, row_id).update(fields)


def _entry(key: str, index: int = 0, **fields: object) -> _Mutation:
    """Return a mutation that overwrites fields of one entry of a list key."""
    return lambda twin: twin[key][index].update(fields)


def _clause(**fields: object) -> _Mutation:
    return lambda twin: twin["decision_trace"][0]["clauses"][0].update(fields)


_NO_RUN = {"passed": 0, "failed": 0}

_RELEASE_CASES: dict[str, tuple[_Mutation, str]] = {
    "row dropped silently": (
        lambda t: t["rows"].pop(0),
        "ADR-0000: baseline row is missing",
    ),
    "baseline rewritten": (
        _set("ADR-0001", baseline_verdict="gap"),
        "ADR-0001: baseline_verdict differs from S4",
    ),
    "baseline invented for a new row": (
        _set("ADR-0028.3", baseline_verdict="gap"),
        "ADR-0028.3: baseline_verdict differs from S4",
    ),
    "regression called unchanged": (
        _set("ADR-0000", verdict="untested"),
        "ADR-0000: change is unchanged, expected regressed",
    ),
    "fix called unchanged": (
        _set("ADR-0001", change="unchanged"),
        "ADR-0001: change is unchanged, expected fixed",
    ),
    "same verdict called fixed": (
        _set("ADR-0002", change="fixed"),
        "ADR-0002: change is fixed, expected unchanged",
    ),
    "row stopped applying": (
        _set("ADR-0000", applies=False, verdict=None),
        "ADR-0000: change is unchanged, expected dropped",
    ),
    "row started applying": (
        _set("S7.2", change="unchanged"),
        "S7.2: change is unchanged, expected new",
    ),
    "still n/a called new": (
        _set("S7.1", change="new"),
        "S7.1: change is new, expected unchanged",
    ),
    "new row called unchanged": (
        _set("ADR-0028.3", change="unchanged"),
        "ADR-0028.3: change is unchanged, expected new",
    ),
    "law_changed": (
        _set("ADR-0000", law_changed="no"),
        "ADR-0000: law_changed is not a bool",
    ),
    "baseline_commit": (
        lambda t: t.update(baseline_commit="main"),
        "baseline_commit is not a 40-hex sha",
    ),
    "entry field missing": (
        lambda t: t["defects_rechecked"][0].pop("sha"),
        "defects_rechecked[0]: fields differ",
    ),
    "check result": (
        _entry("antipattern_checks", result="fine"),
        "antipattern_checks[0]: result outside the vocabulary",
    ),
    "defect result": (
        _entry("defects_rechecked", result="ok"),
        "defects_rechecked[0]: result outside the vocabulary",
    ),
    "live status": (
        _entry("live_evidence_not_run", status="done"),
        "live_evidence_not_run[0]: status outside the vocabulary",
    ),
    "adr without an entry": (
        lambda t: t["adr_tests"].pop(0),
        "ADR-0026: no adr_tests entry",
    ),
    "adr test without a mutation": (
        _entry("adr_tests", mutation=None),
        "adr_tests[0]: neither a full mutation record nor a gap row",
    ),
    "adr test failing before": (
        _entry("adr_tests", before={"passed": 1, "failed": 1}),
        "adr_tests[0]: the test did not pass before the mutation",
    ),
    "adr test that never ran": (
        _entry("adr_tests", before=_NO_RUN),
        "adr_tests[0]: the test did not pass before the mutation",
    ),
    "adr test that never failed": (
        _entry("adr_tests", after={"passed": 1, "failed": 0}),
        "adr_tests[0]: the test did not fail under the mutation",
    ),
    "adr test and gap row": (
        _entry("adr_tests", 3, node="tests/test_seam.py::test_seam"),
        "adr_tests[3]: both a mutation record and a gap row",
    ),
    "gap row unknown": (
        _entry("adr_tests", 3, gap_row="ADR-0028.9"),
        "adr_tests[3]: gap_row is not an open row of that ADR",
    ),
    "gap row of another adr": (
        _entry("adr_tests", 3, gap_row="ADR-0002"),
        "adr_tests[3]: gap_row is not an open row of that ADR",
    ),
    "gap row that conforms": (
        _set("ADR-0028.3", verdict="conforms"),
        "adr_tests[3]: gap_row is not an open row of that ADR",
    ),
    "anti-pattern skipped": (
        lambda t: t["antipattern_checks"].pop(0),
        "antipattern_checks do not match the §8 items one to one",
    ),
    "anti-pattern twice": (
        lambda t: t["antipattern_checks"].append(_check(1, "clear")),
        "antipattern_checks do not match the §8 items one to one",
    ),
    "n/a with no reason": (
        _entry("antipattern_checks", 1, reason=None),
        "§8.2: not_applicable with no reason",
    ),
    "clear with no command": (
        _entry("antipattern_checks", command=None),
        "§8.1: a result with no command or hit count",
    ),
    "clear with no hit count": (
        _entry("antipattern_checks", hits=None),
        "§8.1: a result with no command or hit count",
    ),
    "hits unexplained": (
        _entry("antipattern_checks", dispositions=[]),
        "§8.1: hits with no disposition",
    ),
    "decision skipped": (
        lambda t: t["decision_trace"].pop(),
        "decision_trace is not D-1 to D-5",
    ),
    "decision with no clause": (
        _entry("decision_trace", clauses=[]),
        "D-1: no clause",
    ),
    "clause status": (
        _clause(status="likely"),
        "D-1: clause status outside the vocabulary",
    ),
    "proven on nothing": (
        _clause(evidence=[]),
        "D-1: a clause above unproven has no evidence",
    ),
    "defect with no test": (
        _entry("defects_rechecked", tests=[]),
        "#1: re-checked with no test or no reverted change",
    ),
    "defect with no revert": (
        _entry("defects_rechecked", reverted=""),
        "#1: re-checked with no test or no reverted change",
    ),
    "blocking gap unlisted": (
        _set("ADR-0002", gap={"class": _BLOCKS, "ticket": 5}),
        "open_blocking_gaps differ from the blocks-2.0 rows",
    ),
    "verdict": (
        lambda t: t.update(verdict=_FAIL),
        "verdict is fail, expected pass",
    ),
}


def _blocked(**fields: object) -> _Mutation:
    def mutate(twin: dict[str, Any]) -> None:
        _block(twin, accepted=False)
        twin["open_blocking_gaps"][0].update(fields)

    return mutate


_BLOCKED_CASES: dict[str, tuple[_Mutation, str]] = {
    "blocking gap on other rows": (
        _blocked(rows=["ADR-0000"]),
        "open_blocking_gaps differ from the blocks-2.0 rows",
    ),
    "blocking gap with no reason": (
        _blocked(why_blocks=""),
        "#5: blocking gap with no reason or no way to close it",
    ),
    "blocking gap with no closing": (
        _blocked(closing=""),
        "#5: blocking gap with no reason or no way to close it",
    ),
}

_TRIGGER_CASES: dict[str, _Mutation] = {
    "regressed row": _set("ADR-0000", verdict="untested", change="regressed"),
    "unaccepted blocking gap": lambda t: _block(t, accepted=False),
    "decision not proven": _clause(status="partial"),
    "ADR with no failing test": _entry("adr_tests", after={"passed": 1, "failed": 0}),
    "anti-pattern violation": _entry("antipattern_checks", result="violation"),
}


class TestReleaseProblems:
    def test_a_passing_twin_has_none(self) -> None:
        assert release_problems(_passing_twin(), _baseline()) == []

    @pytest.mark.parametrize("case", [*_RELEASE_CASES, *_BLOCKED_CASES])
    def test_each_rule_reports(self, case: str) -> None:
        mutate, problem = (_RELEASE_CASES | _BLOCKED_CASES)[case]
        twin = _passing_twin()
        mutate(twin)

        assert problem in release_problems(twin, _baseline())

    def test_a_dropped_row_is_accepted_when_it_no_longer_applies(self) -> None:
        twin = _passing_twin()
        _set("ADR-0000", applies=False, verdict=None, change="dropped")(twin)

        assert release_problems(twin, _baseline()) == []

    def test_an_unproven_clause_needs_no_evidence(self) -> None:
        twin = _passing_twin() | {"verdict": _FAIL}
        _clause(status="unproven", evidence=[])(twin)

        assert release_problems(twin, _baseline()) == []


class TestVerdictRule:
    def test_nothing_open_passes(self) -> None:
        assert fail_triggers(_passing_twin()) == []
        assert expected_verdict(_passing_twin()) == _OK

    @pytest.mark.parametrize("trigger", _TRIGGER_CASES)
    def test_each_trigger_alone_fails(self, trigger: str) -> None:
        twin = _passing_twin()
        _TRIGGER_CASES[trigger](twin)

        assert fail_triggers(twin) == [trigger]
        assert expected_verdict(twin) == _FAIL
        assert "verdict is pass, expected fail" in release_problems(twin, _baseline())

    def test_an_accepted_gap_passes_with_gaps(self) -> None:
        twin = _passing_twin()
        _block(twin, accepted=True)

        assert expected_verdict(twin) == _OK_WITH_GAPS

    def test_an_adr_with_only_a_gap_row_has_no_failing_test(self) -> None:
        twin = _passing_twin()
        del twin["adr_tests"][2]

        assert fail_triggers(twin) == ["ADR with no failing test"]


# --- The committed artifacts ---


@pytest.fixture(scope="module")
def twin() -> dict[str, Any]:
    payload = json.loads(_RELEASE_JSON.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


@pytest.fixture(scope="module")
def baseline() -> dict[str, Any]:
    payload = json.loads(_BASELINE_JSON.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


@pytest.fixture(scope="module")
def markdown() -> str:
    return _RELEASE_MD.read_text(encoding="utf-8")


class TestCommittedTwin:
    def test_breaks_no_rule(
        self, twin: dict[str, Any], baseline: dict[str, Any]
    ) -> None:
        assert twin["schema_version"] == 1
        assert structural_problems(twin) == []
        assert release_problems(twin, baseline) == []

    def test_a_flipped_verdict_would_be_caught(
        self, twin: dict[str, Any], baseline: dict[str, Any]
    ) -> None:
        other = copy.deepcopy(twin)
        other["verdict"] = _OK if twin["verdict"] == _FAIL else _FAIL

        assert release_problems(other, baseline)

    def test_is_written_canonically(self, twin: dict[str, Any]) -> None:
        canonical = json.dumps(twin, indent=2, sort_keys=True, ensure_ascii=False)

        assert _RELEASE_JSON.read_text(encoding="utf-8") == canonical + "\n"

    def test_baseline_is_the_s4_audited_commit(
        self, twin: dict[str, Any], baseline: dict[str, Any]
    ) -> None:
        assert twin["baseline_commit"] == baseline["audited_commit"]
        assert twin["audited_commit"] != twin["baseline_commit"]

    def test_accepts_no_gap_for_the_operator(self, twin: dict[str, Any]) -> None:
        assert not [g for g in twin["open_blocking_gaps"] if g["accepted_by_operator"]]


class TestCommittedMarkdown:
    def test_verdict_table_matches_the_twin(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        cells = [
            [cell.strip() for cell in line.strip("|").split("|")]
            for line in _section(markdown, "Verdict table").splitlines()
            if line.startswith("| ")
        ]
        found = [(c[0], c[5], c[6], c[7]) for c in cells if _ROW_ID_RE.fullmatch(c[0])]

        assert found == [
            (
                row["id"],
                row["baseline_verdict"] or "-",
                row["verdict"] or "n/a",
                row["change"],
            )
            for row in twin["rows"]
        ]

    def test_leads_with_the_verdict_and_names_both_commits(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        intro = markdown.split("\n## ", 1)[0]

        assert f"**Verdict: {twin['verdict']}**" in intro
        assert twin["audited_commit"] in intro
        assert twin["baseline_commit"] in intro
        assert f"{_MILESTONE_BASE}..{twin['audited_commit']}" in markdown

    def test_lists_the_same_adrs_as_not_law(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        listed = re.findall(
            r"^- ADR-(\d{4})", _section(markdown, "Not counted as law"), re.MULTILINE
        )

        assert {int(number) for number in listed} == _not_law_numbers(twin)

    def test_the_roadmap_links_the_report(self) -> None:
        release = _section(_ROADMAP_MD.read_text(encoding="utf-8"), "Release sequence")

        assert f"]({_RELEASE_MD.name})" in release


class TestPrivacy:
    def test_twin(self, twin: dict[str, Any]) -> None:
        strings = json_strings(twin)

        assert [s for s in strings if _private_parts(s) or scan_private(s)] == []

    def test_markdown(self, markdown: str) -> None:
        lines = markdown.splitlines()

        assert [s for s in lines if _private_parts(s) or scan_private(s)] == []
