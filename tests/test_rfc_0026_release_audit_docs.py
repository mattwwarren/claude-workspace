"""Pin the RFC 0026 A5 conformance re-audit: report and JSON twin (#4449, #4587).

The twin extends the S4 schema, so the S4 ``structural_problems`` applies to it
unchanged. ``release_problems`` adds what a re-audit claims on top: how each row
moved against the S4 baseline, one failing test per 2.0 ADR, the anti-pattern
scan of the milestone diff, the D-1 to D-5 trace, and a verdict that follows
from them. A clause is ``proven`` by a test or a rehearsal, or is an ``accepted
gap``: one of the ten clauses the operator's acceptance of 2026-12-26 was given
against. Any other clause that is not proven fails. Both read the twins alone.
The S4 ``live_problems`` is run by hand at the audited commit, never here: a
snapshot must not fail a later PR.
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
_AUDITED_COMMIT = "64d9eb2ddbfdaac52d79892c1efb7dd83803e993"
_FIRST_AUDITED_COMMIT = "dc50fdfa7b9393b1c5de092b130509a905ed76b2"
_RANK = {"gap": 0, "untested": 1, "conforms": 2}
_RELEASE_ADRS = (26, 27, 28)
_DECISIONS = ["D-1", "D-2", "D-3", "D-4", "D-5"]
_FAIL = "fail"
_OK_WITH_GAPS = "pass-with-accepted-gaps"
_OK = "pass"

_ACCEPTED = "accepted gap"
_ACCEPTANCE = "operator acceptance of 2026-12-26"
# Each clause status, with the ``basis`` values it allows.
_CLAUSE_STATUSES: dict[str, set[str | None]] = {
    "proven": {"test", "rehearsal"},
    _ACCEPTED: {_ACCEPTED},
    "partial": {None},
    "unproven": {None},
}
# The clauses the first audit left unproven. The acceptance was given against
# these ten, so no other clause can rest on it.
_ACCEPTABLE_CLAUSES = frozenset(
    {
        ("D-1", "Start with one issue and no dispatch tick"),
        ("D-1", "Allow gh and harness workers"),
        ("D-1", "Intermediate operators own ticks or a session loop"),
        ("D-1", "Advanced operators run services"),
        ("D-2", "Verify repository permissions separately"),
        ("D-3", "Skills guide choices within a phase"),
        ("D-3", "Relax and hold stops in a live queue"),
        ("D-4", "Test Claude Code, Codex and OpenCode individually"),
        (
            "D-4",
            "Isolate demonstrated limitations by capability, "
            "including OpenCode notification gaps",
        ),
        (
            "D-4",
            "Carry forward tested native mechanisms and avoid a new policy service",
        ),
    }
)
# Open tickets the ticket or the operator said to list, never to block on.
_LISTED_TICKETS = {
    *(2525, 4457, 4458, 4459, 4460, 4505, 4584, 4588),
    *(4454, 4455, 4456, 4577),
}
_ROW_FIELDS = {"baseline_verdict", "change", "law_changed"}


# --- The shape of every value the re-audit adds ---

type _Check = Callable[[object], bool]


def _is_str(value: object) -> bool:
    return isinstance(value, str)


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_bool(value: object) -> bool:
    return type(value) is bool


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.fullmatch(value))


def _or_none(check: _Check) -> _Check:
    return lambda value: value is None or check(value)


def _list_of(check: _Check) -> _Check:
    return lambda value: isinstance(value, list) and all(map(check, value))


def _record(**fields: _Check) -> _Check:
    """Return a check for a dict with exactly these keys, each value passing."""
    return lambda value: (
        isinstance(value, dict)
        and set(value) == set(fields)
        and all(check(value[key]) for key, check in fields.items())
    )


def _one_of(*allowed: object) -> _Check:
    """Return a vocabulary check that also rejects an equal value of another type."""
    return lambda value: type(value) in {str, int} and value in allowed


_RUN = _or_none(_record(passed=_is_int, failed=_is_int))

# Fields whose value must have a given type or nested key set.
_ENTRY_TYPES: dict[str, dict[str, _Check]] = {
    "adr_tests": {
        "invariant": _or_none(_is_int),
        "node": _or_none(_is_str),
        "mutation": _or_none(_is_str),
        "before": _RUN,
        "after": _RUN,
        "gap_row": _or_none(_is_str),
    },
    "antipattern_checks": {
        "item": _is_int,
        "command": _or_none(_is_str),
        "hits": _or_none(_is_int),
        "dispositions": _list_of(_record(sites=_is_str, note=_is_str)),
        "reason": _or_none(_is_str),
    },
    "decision_trace": {
        "decision": _is_str,
        "clauses": _list_of(
            _record(
                text=_is_text,
                evidence=_list_of(_is_str),
                status=_is_str,
                basis=_or_none(_one_of("test", "rehearsal", _ACCEPTED)),
            )
        ),
    },
    "defects_rechecked": {
        "issue": _is_int,
        "pr": _is_int,
        "sha": _is_sha,
        "tests": _list_of(_is_str),
        "reverted": _is_str,
    },
    "live_evidence_not_run": {
        "doc": _is_str,
        "cell": _is_str,
        "ticket": _or_none(_is_int),
    },
    "open_blocking_gaps": {
        "ticket": _is_int,
        "rows": _list_of(_is_str),
        "why_blocks": _is_str,
        "closing": _is_str,
        "accepted_by_operator": _is_bool,
    },
}
# Fields whose value must come from a closed set.
_ENTRY_VALUES: dict[str, dict[str, _Check]] = {
    "adr_tests": {"adr": _one_of(*_RELEASE_ADRS)},
    "antipattern_checks": {
        "result": _one_of("clear", "violation", "not_applicable"),
    },
    "defects_rechecked": {"result": _one_of("held", "not_held")},
    "live_evidence_not_run": {"status": _one_of("untested", "partial")},
}
_IS_VERDICT = _one_of(_FAIL, _OK_WITH_GAPS, _OK)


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


def _entry_problems(key: str, entries: object) -> Iterator[str]:
    if not isinstance(entries, list):
        yield f"{key} is not a list"
        return
    types, values = _ENTRY_TYPES[key], _ENTRY_VALUES.get(key, {})
    for index, entry in enumerate(entries):
        label = f"{key}[{index}]"
        if not isinstance(entry, dict) or set(entry) != set(types) | set(values):
            yield f"{label}: fields differ"
            continue
        for field, check in types.items():
            if not check(entry[field]):
                yield f"{label}: {field} is malformed"
        for field, check in values.items():
            if not check(entry[field]):
                yield f"{label}: {field} outside the vocabulary"


def _shape_problems(twin: dict[str, Any]) -> Iterator[str]:
    """Check what the other rules read, so none of them can raise on it."""
    if not _is_sha(twin.get("baseline_commit")):
        yield "baseline_commit is not a 40-hex sha"
    if not _IS_VERDICT(twin.get("verdict")):
        yield "verdict outside the vocabulary"
    for row in twin["rows"]:
        if not set(row) >= _ROW_FIELDS:
            yield f"{row['id']}: re-audit fields are missing"
    for key in _ENTRY_TYPES:
        yield from _entry_problems(key, twin.get(key))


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
        if any(value is not None for value in shown):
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


def _clause_problems(decision: str, clause: dict[str, Any]) -> Iterator[str]:
    status, basis, evidence = clause["status"], clause["basis"], clause["evidence"]
    if status not in _CLAUSE_STATUSES:
        yield f"{decision}: clause status outside the vocabulary"
        return
    if basis not in _CLAUSE_STATUSES[status]:
        yield f"{decision}: basis {basis} on a clause that is {status}"
    if status != "unproven" and not evidence:
        yield f"{decision}: a clause above unproven has no evidence"
    if basis == "test" and not any(item.startswith("tests/") for item in evidence):
        yield f"{decision}: basis test with no test in the evidence"
    if status != _ACCEPTED:
        return
    if (decision, clause["text"]) not in _ACCEPTABLE_CLAUSES:
        yield f"{decision}: the acceptance does not cover this clause"
    if not any(_ACCEPTANCE in item for item in evidence):
        yield f"{decision}: accepted gap that does not cite the acceptance"


def _trace_problems(twin: dict[str, Any]) -> Iterator[str]:
    if [entry["decision"] for entry in twin["decision_trace"]] != _DECISIONS:
        yield "decision_trace is not D-1 to D-5"
    for entry in twin["decision_trace"]:
        if not entry["clauses"]:
            yield f"{entry['decision']}: no clause"
        for clause in entry["clauses"]:
            yield from _clause_problems(entry["decision"], clause)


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


def _clauses(twin: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for entry in twin["decision_trace"] for c in entry["clauses"]]


def _accepted_clauses(twin: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in _clauses(twin) if c["status"] == _ACCEPTED]


def fail_triggers(twin: dict[str, Any]) -> list[str]:
    """Return the conditions that force ``fail``, in the order the rule lists them."""
    pinned = {
        entry["adr"]
        for entry in twin["adr_tests"]
        if entry["after"] and entry["after"]["failed"]
    }
    checks = {
        "regressed row": any(row["change"] == "regressed" for row in twin["rows"]),
        "unaccepted blocking gap": any(
            not gap["accepted_by_operator"] for gap in twin["open_blocking_gaps"]
        ),
        "decision not proven": any(
            clause["status"] not in {"proven", _ACCEPTED} for clause in _clauses(twin)
        ),
        "ADR with no failing test": bool(set(_RELEASE_ADRS) - pinned),
        "anti-pattern violation": any(
            check["result"] == "violation" for check in twin["antipattern_checks"]
        ),
    }
    return [name for name, hit in checks.items() if hit]


def expected_verdict(twin: dict[str, Any]) -> str:
    if fail_triggers(twin):
        return _FAIL
    accepted = _accepted_clauses(twin) or twin["open_blocking_gaps"]
    return _OK_WITH_GAPS if accepted else _OK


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


_CLAUSE = {
    "text": "one",
    "evidence": ["tests/test_seam.py::test_seam"],
    "status": "proven",
    "basis": "test",
}


def _passing_twin() -> dict[str, Any]:
    """Return a twin whose verdict is ``pass`` and which breaks no rule."""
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
            {"decision": name, "clauses": [dict(_CLAUSE)]} for name in _DECISIONS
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


def _accept(**fields: object) -> _Mutation:
    """Make the D-1 clause one the acceptance covers, then overwrite *fields*."""
    accepted: dict[str, object] = {
        "text": "Allow gh and harness workers",
        "evidence": [f"#4449: {_ACCEPTANCE}"],
        "status": _ACCEPTED,
        "basis": _ACCEPTED,
    }
    return _clause(**(accepted | fields))


def _malformed(key: str, field: str, value: object) -> tuple[_Mutation, str]:
    return _entry(key, 0, **{field: value}), f"{key}[0]: {field} is malformed"


def _malformed_gap(field: str, value: object) -> tuple[_Mutation, str]:
    mutate, problem = _malformed("open_blocking_gaps", field, value)

    def blocked(twin: dict[str, Any]) -> None:
        _block(twin, accepted=False)
        mutate(twin)

    return blocked, problem


def _bad_clause(value: object) -> tuple[_Mutation, str]:
    return _malformed("decision_trace", "clauses", [value])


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
    "empty node beside a gap row": (
        _entry("adr_tests", 3, node=""),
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
    "partial with a basis": (
        _clause(status="partial"),
        "D-1: basis test on a clause that is partial",
    ),
    "unproven with a basis": (
        _clause(status="unproven", basis="rehearsal"),
        "D-1: basis rehearsal on a clause that is unproven",
    ),
    "proven with no basis": (
        _clause(basis=None),
        "D-1: basis None on a clause that is proven",
    ),
    "proven by the acceptance": (
        _accept(status="proven"),
        "D-1: basis accepted gap on a clause that is proven",
    ),
    "accepted on a test": (
        _accept(basis="test"),
        "D-1: basis test on a clause that is accepted gap",
    ),
    "basis test without one": (
        _clause(evidence=["docs/a.md: worked"]),
        "D-1: basis test with no test in the evidence",
    ),
    "accepted outside the ten": (
        _accept(text="Keep the existing singleton lock"),
        "D-1: the acceptance does not cover this clause",
    ),
    "accepted without the acceptance": (
        _accept(evidence=["docs/a.md: untested"]),
        "D-1: accepted gap that does not cite the acceptance",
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


_SHAPE_CASES: dict[str, tuple[_Mutation, str]] = {
    "baseline_commit not a string": (
        lambda t: t.update(baseline_commit=None),
        "baseline_commit is not a 40-hex sha",
    ),
    "verdict unknown": (
        lambda t: t.update(verdict="maybe"),
        "verdict outside the vocabulary",
    ),
    "row without its re-audit fields": (
        lambda t: _by_id(t, "ADR-0000").pop("change"),
        "ADR-0000: re-audit fields are missing",
    ),
    "list key missing": (
        lambda t: t.pop("adr_tests"),
        "adr_tests is not a list",
    ),
    "entry not a dict": (
        lambda t: t["adr_tests"].insert(0, None),
        "adr_tests[0]: fields differ",
    ),
    "adr not a 2.0 ADR": (
        _entry("adr_tests", adr=99),
        "adr_tests[0]: adr outside the vocabulary",
    ),
    "vocabulary value of another type": (
        _entry("adr_tests", adr=26.0),
        "adr_tests[0]: adr outside the vocabulary",
    ),
    "invariant": _malformed("adr_tests", "invariant", "1"),
    "node": _malformed("adr_tests", "node", 1),
    "mutation": _malformed("adr_tests", "mutation", ["x"]),
    "before": _malformed("adr_tests", "before", {"passed": 1}),
    "after": _malformed("adr_tests", "after", {"passed": 0, "failed": "1"}),
    "gap_row": _malformed("adr_tests", "gap_row", 3),
    "item": _malformed("antipattern_checks", "item", "1"),
    "command": _malformed("antipattern_checks", "command", 1),
    "hits": _malformed("antipattern_checks", "hits", "1"),
    "disposition empty": _malformed("antipattern_checks", "dispositions", [{}]),
    "disposition sites": _malformed(
        "antipattern_checks", "dispositions", [{"sites": 1, "note": "read"}]
    ),
    "disposition note": _malformed(
        "antipattern_checks", "dispositions", [{"sites": "src", "note": None}]
    ),
    "reason": _malformed("antipattern_checks", "reason", 1),
    "decision": _malformed("decision_trace", "decision", 1),
    "clause with no text key": _bad_clause({"evidence": [], "status": "proven"}),
    "clause with blank text": _bad_clause(_CLAUSE | {"text": " "}),
    "clause evidence not a list": _bad_clause(_CLAUSE | {"evidence": "a test"}),
    "clause evidence not strings": _bad_clause(_CLAUSE | {"evidence": [1]}),
    "clause status not a string": _bad_clause(_CLAUSE | {"status": []}),
    "clause basis unknown": _bad_clause(_CLAUSE | {"basis": "belief"}),
    "issue": _malformed("defects_rechecked", "issue", "1"),
    "pr": _malformed("defects_rechecked", "pr", None),
    "sha": _malformed("defects_rechecked", "sha", "main"),
    "tests": _malformed("defects_rechecked", "tests", "tests/test_seam.py"),
    "reverted": _malformed("defects_rechecked", "reverted", 1),
    "doc": _malformed("live_evidence_not_run", "doc", None),
    "cell": _malformed("live_evidence_not_run", "cell", 1),
    "live ticket": _malformed("live_evidence_not_run", "ticket", "4422"),
    "gap ticket": _malformed_gap("ticket", "5"),
    "gap rows": _malformed_gap("rows", "ADR-0002"),
    "why_blocks": _malformed_gap("why_blocks", 1),
    "closing": _malformed_gap("closing", None),
    "accepted_by_operator": _malformed_gap("accepted_by_operator", "no"),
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
    "decision not proven": _clause(status="partial", basis=None),
    "ADR with no failing test": _entry("adr_tests", after={"passed": 1, "failed": 0}),
    "anti-pattern violation": _entry("antipattern_checks", result="violation"),
}


class TestReleaseProblems:
    def test_a_passing_twin_has_none(self) -> None:
        assert release_problems(_passing_twin(), _baseline()) == []

    @pytest.mark.parametrize("case", [*_RELEASE_CASES, *_BLOCKED_CASES, *_SHAPE_CASES])
    def test_each_rule_reports(self, case: str) -> None:
        mutate, problem = (_RELEASE_CASES | _BLOCKED_CASES | _SHAPE_CASES)[case]
        twin = _passing_twin()
        mutate(twin)

        assert problem in release_problems(twin, _baseline())

    def test_a_dropped_row_is_accepted_when_it_no_longer_applies(self) -> None:
        twin = _passing_twin()
        _set("ADR-0000", applies=False, verdict=None, change="dropped")(twin)

        assert release_problems(twin, _baseline()) == []

    def test_an_unproven_clause_needs_no_evidence(self) -> None:
        twin = _passing_twin() | {"verdict": _FAIL}
        _clause(status="unproven", basis=None, evidence=[])(twin)

        assert release_problems(twin, _baseline()) == []

    def test_a_rehearsal_needs_no_test(self) -> None:
        twin = _passing_twin()
        _clause(basis="rehearsal", evidence=["docs/a.md: worked"])(twin)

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

    def test_an_accepted_clause_passes_with_gaps(self) -> None:
        twin = _passing_twin() | {"verdict": _OK_WITH_GAPS}
        _accept()(twin)

        assert fail_triggers(twin) == []
        assert release_problems(twin, _baseline()) == []

    def test_a_partial_clause_beside_an_accepted_one_still_fails(self) -> None:
        twin = _passing_twin()
        _accept()(twin)
        twin["decision_trace"][1]["clauses"][0].update(status="partial", basis=None)

        assert fail_triggers(twin) == ["decision not proven"]
        assert expected_verdict(twin) == _FAIL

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
        assert twin["audited_commit"] == _AUDITED_COMMIT

    def test_accepts_no_gap_for_the_operator(self, twin: dict[str, Any]) -> None:
        assert not [g for g in twin["open_blocking_gaps"] if g["accepted_by_operator"]]

    def test_an_accepted_clause_leaves_its_cells_listed(
        self, twin: dict[str, Any]
    ) -> None:
        assert not _accepted_clauses(twin) or twin["live_evidence_not_run"]


def _clause_label(clause: dict[str, Any]) -> str:
    """Return the bold text that opens a clause's bullet in the report."""
    shown = f" ({clause['basis']})" if clause["status"] == "proven" else ""
    return f"{clause['text']}: {clause['status']}{shown}"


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

    def test_decision_trace_matches_the_twin(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        found = re.findall(
            r"^(?:### (D-\d)$|- \*\*(.+?)\.\*\*)",
            _section(markdown, "Decision trace"),
            re.MULTILINE,
        )

        assert [decision or bullet for decision, bullet in found] == [
            line
            for entry in twin["decision_trace"]
            for line in (entry["decision"], *map(_clause_label, entry["clauses"]))
        ]

    def test_says_what_changed_since_the_first_audit(self, markdown: str) -> None:
        changes = _section(markdown, "Changes since the first A5 audit")

        assert _FIRST_AUDITED_COMMIT in changes
        assert f"`{_FAIL}`" in changes

    def test_names_every_ticket_that_does_not_block(self, markdown: str) -> None:
        named = {int(number) for number in re.findall(r"#(\d+)", markdown)}

        assert named >= _LISTED_TICKETS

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
