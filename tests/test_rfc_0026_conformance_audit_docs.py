"""Pin the RFC 0026 S4 conformance audit: the report and its JSON twin (#4448).

Two validator layers. ``structural_problems`` reads only the twin, so CI can run
it against the committed artifacts for good. ``live_problems`` resolves the
twin's citations against a tree. CI runs it on a synthetic repo only: the audit
is a snapshot of one commit, and a later rename must not fail an unrelated PR.
Run it against the real tree at audit time, and with ``at_audited_commit=False``
when the checklist is re-run at the release candidate.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from tests._shared.json_walk import json_strings
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_AUDIT_JSON = _REPO_ROOT / "docs" / "rfc-0026-s4-conformance-audit-2026-12.json"
_AUDIT_MD = _REPO_ROOT / "docs" / "rfc-0026-s4-conformance-audit-2026-12.md"

_PATH_AREAS = frozenset(
    {
        "onboarding_setup_writes",
        "finalize_helper_auto_merge",
        "stage_walk_advance",
        "gate_recipes",
        "signoff_finalize_gate",
        "claim_screening",
        "dispatch_loop_lock_shutdown",
        "reconcile_reap",
        "operator_channel_delivery",
    }
)
_VERDICTS = ("conforms", "gap", "untested")
_BLOCKS = "blocks-2.0"
_FOLLOW_UP = "follow-up"
_MODULE_SIZE_ROWS = frozenset({"S7.6", "S8.6"})
_ADR_STATUSES = frozenset({"Accepted", "Proposed", "Deferred", "Superseded"})
_DECISION_TICKET = 2525
_DECISION_CHECKED_TICKET = 4423

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_ROW_ID_RE = re.compile(r"(?:ADR-(\d{4})|S([78])\.(\d+))(?:\.\d+)?")
_STATUS_RE = re.compile(r"^\*\*Status:\*\*\s+(\S+)", re.MULTILINE)
_ITEM_RE = re.compile(r"^(\d+)\. ", re.MULTILINE)
_REFERENCE_ROW_RE = re.compile(r"^\| \[(\d{4})\].*superseded by", re.MULTILINE)


# --- Inventory, derived from a tree ---


def _adr_status(text: str) -> str:
    """Return the first token after ``**Status:**``, or an empty string."""
    match = _STATUS_RE.search(text)
    return match.group(1) if match else ""


def _superseded_in_effect(architecture_text: str) -> set[int]:
    """Return the ADR numbers the Reference Table marks ``superseded by``."""
    table = architecture_text.split("## Reference Table", 1)[1]
    return {int(number) for number in _REFERENCE_ROW_RE.findall(table)}


def _adr_files(repo: Path) -> dict[int, Path]:
    return {
        int(path.name[:4]): path
        for path in (repo / "docs" / "adr").glob("[0-9][0-9][0-9][0-9]-*.md")
    }


def _adr_numbers(repo: Path) -> set[int]:
    return set(_adr_files(repo))


def _architecture_items(repo: Path) -> tuple[set[int], set[int]]:
    """Return the §7 and §8 item numbers ARCHITECTURE.md carries."""
    text = (repo / "ARCHITECTURE.md").read_text(encoding="utf-8")
    after_s7 = text.split("## §7 Principles", 1)[1]
    s7_text, after_s8 = after_s7.split("## §8 Anti-patterns", 1)
    s8_text = after_s8.split("## Reference Table", 1)[0]
    s7, s8 = ({int(n) for n in _ITEM_RE.findall(t)} for t in (s7_text, s8_text))
    return s7, s8


def _architecture_record(s7: set[int], s8: set[int]) -> dict[str, list[int]]:
    """Return the twin's ``architecture`` value for these item numbers."""
    return {
        "s7_items": sorted(s7),
        "s8_items": sorted(s8),
        "s8_absent": sorted(set(range(1, max(s8) + 1)) - s8),
        "s7_without_inverse": sorted(s7 - s8),
    }


# --- Structural layer: the twin alone ---


def _row_adr(row: dict[str, Any]) -> int | None:
    match = _ROW_ID_RE.fullmatch(row["id"])
    return int(match.group(1)) if match and match.group(1) else None


def _not_law_numbers(twin: dict[str, Any]) -> set[int]:
    return {entry["adr"] for entry in twin["not_law"]}


def _header_problems(twin: dict[str, Any]) -> Iterator[str]:
    if not _SHA_RE.fullmatch(twin["audited_commit"]):
        yield "audited_commit is not a 40-hex sha"
    if twin["adr_max"] != max(twin["adr_numbers"]):
        yield "adr_max is not max(adr_numbers)"


def _coverage_problems(twin: dict[str, Any]) -> Iterator[str]:
    """Every recorded ADR and §7/§8 item is classified, exactly once."""
    in_rows = {_row_adr(row) for row in twin["rows"]}
    not_law = _not_law_numbers(twin)
    for number in twin["adr_numbers"]:
        if number not in in_rows | not_law:
            yield f"ADR-{number:04d} is in neither rows nor not_law"
        if number in in_rows & not_law:
            yield f"ADR-{number:04d} is in both rows and not_law"
    matches = [_ROW_ID_RE.fullmatch(row["id"]) for row in twin["rows"]]
    covered = {(m.group(2), int(m.group(3))) for m in matches if m and m.group(2)}
    for section in ("7", "8"):
        for item in twin["architecture"][f"s{section}_items"]:
            if (section, item) not in covered:
                yield f"S{section}.{item} has no row"


def _identity_problems(twin: dict[str, Any]) -> Iterator[str]:
    for row_id, seen in Counter(row["id"] for row in twin["rows"]).items():
        if seen > 1:
            yield f"{row_id}: duplicate row id"
        if not _ROW_ID_RE.fullmatch(row_id):
            yield f"{row_id}: malformed row id"


def _conforms_problems(row: dict[str, Any], twin: dict[str, Any]) -> Iterator[str]:
    if not row["tests"]:
        yield f"{row['id']}: conforms with no test"
    if not row["enforcement"]:
        yield f"{row['id']}: conforms with no enforcement point"
    for test in row["tests"]:
        if test["node"].split("::", 1)[0] in twin["tests_added"]:
            yield f"{row['id']}: conforms names a test this PR adds"


def _gap_problems(row: dict[str, Any], twin: dict[str, Any]) -> Iterator[str]:
    gap = row["gap"] or {}
    classes = {t["number"]: t["class"] for t in twin["tickets"]}
    if not gap.get("ticket"):
        yield f"{row['id']}: gap with no ticket"
    elif gap["ticket"] not in classes:
        yield f"{row['id']}: gap ticket is not in tickets"
    elif classes[gap["ticket"]] != gap.get("class"):
        yield f"{row['id']}: gap class differs from its ticket"
    if gap.get("class") not in {_BLOCKS, _FOLLOW_UP}:
        yield f"{row['id']}: invalid gap class"
    if gap.get("class") == _BLOCKS and not gap.get("affects"):
        yield f"{row['id']}: blocks-2.0 with empty affects"


def _untested_problems(row: dict[str, Any], twin: dict[str, Any]) -> Iterator[str]:
    handling = row["untested_handling"] or {}
    ticket = handling.get("ticket")
    if not ticket and not handling.get("pinning_test"):
        yield f"{row['id']}: untested with neither ticket nor pinning test"
    if ticket and ticket not in {t["number"] for t in twin["tickets"]}:
        yield f"{row['id']}: untested ticket is not in tickets"


_VERDICT_CHECKS: dict[
    str, Callable[[dict[str, Any], dict[str, Any]], Iterator[str]]
] = {
    "conforms": _conforms_problems,
    "gap": _gap_problems,
    "untested": _untested_problems,
}


def _stale_field_problems(row: dict[str, Any]) -> Iterator[str]:
    """``gap`` and ``untested_handling`` belong to their own verdicts only."""
    for field, verdict in (("gap", "gap"), ("untested_handling", "untested")):
        if row[field] and row["verdict"] != verdict:
            yield f"{row['id']}: {field} on a row whose verdict is not {verdict}"


def _verdict_problems(twin: dict[str, Any]) -> Iterator[str]:
    for row in twin["rows"]:
        yield from _stale_field_problems(row)
        if not row["applies"]:
            if not row["applies_basis"]:
                yield f"{row['id']}: applies is false with no reason"
            if row["verdict"] is not None:
                yield f"{row['id']}: a verdict on a row that does not apply"
        elif row["verdict"] not in _VERDICTS:
            yield f"{row['id']}: verdict outside the vocabulary"
        else:
            yield from _VERDICT_CHECKS[row["verdict"]](row, twin)


def _module_problems(twin: dict[str, Any]) -> Iterator[str]:
    """A module-size verdict follows the cohesion judgements, never a count."""
    for row in twin["rows"]:
        assessments = row.get("module_assessments")
        if (row["id"] in _MODULE_SIZE_ROWS) != bool(assessments):
            yield f"{row['id']}: module_assessments belong to the module-size rows"
        mixing = [a["path"] for a in assessments or [] if a["mixes_unrelated_concerns"]]
        if assessments and bool(mixing) != (row["verdict"] == "gap"):
            yield f"{row['id']}: module-size verdict contradicts its assessments"
        for assessment in assessments or []:
            if not assessment["basis"].strip():
                yield f"{row['id']}: {assessment['path']} has no cohesion basis"
        for path in mixing:
            if path not in (row["gap"] or {}).get("summary", ""):
                yield f"{row['id']}: gap summary does not name {path}"


def _area_problems(twin: dict[str, Any]) -> Iterator[str]:
    if set(twin["path_areas"]) != _PATH_AREAS:
        yield "path_areas keys differ from the nine audited areas"
    touched = {p for row in twin["rows"] if row["applies"] for p in row["paths"]}
    for area in sorted(_PATH_AREAS - touched):
        yield f"{area}: no applicable row"


def _dependency_problems(twin: dict[str, Any]) -> Iterator[str]:
    """One dependency line per (affected, gap) pair, and no stray line."""
    gaps = [row["gap"] for row in twin["rows"] if row["gap"]]
    wanted = {
        (affected, gap["ticket"])
        for gap in gaps
        if gap["class"] == _BLOCKS
        for affected in gap["affects"]
    }
    found = Counter(
        (line["affected_ticket"], line["gap_ticket"])
        for line in twin["dependency_lines"]
    )
    for affected, ticket in sorted(wanted | set(found), key=str):
        expected = int((affected, ticket) in wanted)
        if found[affected, ticket] != expected:
            yield (
                f"#{affected} on #{ticket}: {found[affected, ticket]} dependency "
                f"lines, expected {expected}"
            )


def _ticket_problems(twin: dict[str, Any]) -> Iterator[str]:
    for ticket in twin["tickets"]:
        if ticket["number"] is None:
            yield f"ticket {ticket['title']!r} has no number"
    decision = [t for t in twin["tickets"] if t["number"] == _DECISION_TICKET]
    condition = decision[0]["condition"] if decision else None
    if not condition:
        yield f"#{_DECISION_TICKET}: condition is missing"
        return
    affected = {
        number
        for row in twin["rows"]
        if row["gap"] and row["gap"]["ticket"] == _DECISION_TICKET
        for number in row["gap"]["affects"]
    }
    expected = _FOLLOW_UP if condition["holds"] else _BLOCKS
    if decision[0]["class"] != expected:
        yield f"#{_DECISION_TICKET}: class contradicts its condition"
    if not condition["holds"] and _DECISION_CHECKED_TICKET not in affected:
        yield f"#{_DECISION_TICKET}: must affect #{_DECISION_CHECKED_TICKET}"


def _count_problems(twin: dict[str, Any]) -> Iterator[str]:
    tally = Counter(row["verdict"] for row in twin["rows"])
    expected = {verdict: tally[verdict] for verdict in _VERDICTS}
    expected["not_applicable"] = sum(not row["applies"] for row in twin["rows"])
    if twin["counts"] != expected:
        yield "counts disagree with the rows"


def structural_problems(twin: dict[str, Any]) -> list[str]:
    """Return one string per rule the twin breaks, reading nothing but the twin."""
    checks = (
        _header_problems,
        _coverage_problems,
        _identity_problems,
        _verdict_problems,
        _module_problems,
        _area_problems,
        _dependency_problems,
        _ticket_problems,
        _count_problems,
    )
    return [problem for check in checks for problem in check(twin)]


# --- Live layer: the twin against a tree ---


def _citation_problems(label: str, cited: dict[str, Any], repo: Path) -> Iterator[str]:
    path = repo / cited["path"]
    if not path.is_file():
        yield f"{label}: {cited['path']} does not exist"
        return
    text = path.read_text(encoding="utf-8")
    if not 1 <= cited["line"] <= len(text.splitlines()):
        yield f"{label}: {cited['path']}:{cited['line']} is out of range"
    if cited["symbol"] not in text:
        yield f"{label}: {cited['symbol']} is not in {cited['path']}"


def _test_node_exists(node: str, repo: Path) -> bool:
    """Resolve ``tests/x.py::Class::test`` by parsing, never importing."""
    file_name, *names = node.split("::")
    path = repo / file_name
    if not names or not path.is_file():
        return False
    body: list[ast.stmt] = ast.parse(path.read_text(encoding="utf-8")).body
    for name in names:
        found = [
            stmt
            for stmt in body
            if isinstance(stmt, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and stmt.name == name
        ]
        if not found:
            return False
        body = found[0].body
    return True


def _pinning_problems(
    twin: dict[str, Any], repo: Path, *, at_audited_commit: bool
) -> Iterator[str]:
    """Resolve pinning tests, except ones this PR adds on the audited tree."""
    for row in twin["rows"]:
        node = (row["untested_handling"] or {}).get("pinning_test")
        if not node:
            continue
        file_name = node.split("::", 1)[0]
        added_later = file_name in twin["tests_added"]
        if at_audited_commit and added_later and not (repo / file_name).is_file():
            continue
        if not _test_node_exists(node, repo):
            yield f"{row['id']}: pinning test {node} does not exist"


def _law_problems(twin: dict[str, Any], repo: Path, numbers: set[int]) -> Iterator[str]:
    architecture = (repo / "ARCHITECTURE.md").read_text(encoding="utf-8")
    superseded = _superseded_in_effect(architecture)
    in_rows = {_row_adr(row) for row in twin["rows"]}
    not_law = _not_law_numbers(twin)
    files = _adr_files(repo)
    for number in sorted(numbers):
        status = _adr_status(files[number].read_text(encoding="utf-8"))
        if status not in _ADR_STATUSES:
            yield f"ADR-{number:04d}: unknown status {status!r}"
        is_law = status == "Accepted" and number not in superseded
        if number in in_rows and not is_law:
            yield f"ADR-{number:04d}: has a row but is not law"
        if number in not_law and is_law:
            yield f"ADR-{number:04d}: is law but listed in not_law"


def _numbering_problems(
    twin: dict[str, Any], numbers: set[int], s7: set[int], s8: set[int]
) -> Iterator[str]:
    if sorted(numbers) != twin["adr_numbers"]:
        yield "adr_numbers differ from the tree"
    if _architecture_record(s7, s8) != twin["architecture"]:
        yield "architecture numbering differs from the tree"


def live_problems(
    twin: dict[str, Any], repo: Path, *, at_audited_commit: bool = True
) -> list[str]:
    """Return one string per citation or classification *repo* contradicts.

    With ``at_audited_commit=False`` ADRs and items above the recorded maxima
    are ignored, so a later tree is compared like with like.
    """
    numbers = _adr_numbers(repo)
    s7, s8 = _architecture_items(repo)
    if not at_audited_commit:
        numbers = {n for n in numbers if n <= twin["adr_max"]}
        s7 = {n for n in s7 if n <= max(twin["architecture"]["s7_items"])}
        s8 = {n for n in s8 if n <= max(twin["architecture"]["s8_items"])}
    problems = [
        *_numbering_problems(twin, numbers, s7, s8),
        *_law_problems(twin, repo, numbers),
        *_pinning_problems(twin, repo, at_audited_commit=at_audited_commit),
    ]
    for entry in twin["not_law"]:
        if entry["supersession_marker"]:
            label = f"ADR-{entry['adr']:04d}"
            problems += _citation_problems(label, entry["supersession_marker"], repo)
    for row in twin["rows"]:
        for cited in row["enforcement"]:
            problems += _citation_problems(row["id"], cited, repo)
        problems += [
            f"{row['id']}: test {test['node']} does not exist"
            for test in row["tests"]
            if not _test_node_exists(test["node"], repo)
        ]
        problems += [
            f"{row['id']}: assessed module {module['path']} does not exist"
            for module in row.get("module_assessments") or []
            if not (repo / module["path"]).is_file()
        ]
    return problems


# --- The validator, against a synthetic repo ---

_FAKE_ARCHITECTURE = """\
## §7 Principles

1. One.
2. Two
   3. an indented line is not an item
6. Modules stay under ~1000 lines.

## §8 Anti-patterns

1. Not one.
6. A module that mixes concerns.

## Reference Table

| ADR | Title | Status |
|---|---|---|
| [0001](docs/adr/0001-b.md) | B, partly superseded in its body | Accepted |
| [0003](docs/adr/0003-d.md) | D *(superseded by `e`)* | Accepted |
"""
_FAKE_ADRS = {
    "0000-a.md": "Accepted",
    "0001-b.md": "Accepted — implemented (x)",
    "0002-c.md": "Proposed",
    "0003-d.md": "Accepted",
}
_ASSESSMENT = {"path": "src/seam.py", "mixes_unrelated_concerns": False, "basis": "one"}
_FAKE_TEST = "0\nclass TestSeam:\n    def test_seam(self) -> None: ...\n"


def _row(row_id: str, verdict: str | None = "conforms") -> dict[str, Any]:
    return {
        "id": row_id,
        "applies": verdict is not None,
        "applies_basis": "grep seam",
        "paths": sorted(_PATH_AREAS),
        "enforcement": [{"path": "src/seam.py", "line": 1, "symbol": "seam"}],
        "tests": [{"node": "tests/test_seam.py::TestSeam::test_seam"}],
        "verdict": verdict,
        "gap": None,
        "untested_handling": None,
    }


def _gap(ticket: int, *affects: int) -> dict[str, Any]:
    return {
        "ticket": ticket,
        "class": _BLOCKS if affects else _FOLLOW_UP,
        "affects": list(affects),
        "summary": "the seam is bypassed",
    }


def _ticket(number: int, ticket_class: str | None) -> dict[str, Any]:
    title = f"t{number}"
    return {"number": number, "title": title, "class": ticket_class, "condition": None}


def _valid_twin() -> dict[str, Any]:
    """Return a twin of the synthetic repo with no structural or live problem."""
    size_rows = [_row("S7.6", "untested"), _row("S8.6", "untested")]
    for row in size_rows:
        row["untested_handling"] = {"ticket": 12}
        row["module_assessments"] = [dict(_ASSESSMENT)]
    decision = _ticket(_DECISION_TICKET, _FOLLOW_UP)
    decision["condition"] = {"holds": True}
    return {
        "audited_commit": "a" * 40,
        "adr_numbers": [0, 1, 2, 3],
        "adr_max": 3,
        "architecture": {
            "s7_items": [1, 2, 6],
            "s8_items": [1, 6],
            "s8_absent": [2, 3, 4, 5],
            "s7_without_inverse": [2],
        },
        "tests_added": ["tests/test_new.py"],
        "path_areas": {area: ["src/seam.py"] for area in _PATH_AREAS},
        "rows": [
            _row("ADR-0000"),
            _row("ADR-0001.1"),
            _row("ADR-0001.2", "gap") | {"gap": _gap(11, _DECISION_CHECKED_TICKET)},
            _row("S7.1", "gap") | {"gap": _gap(_DECISION_TICKET) | {"affects": [23]}},
            _row("S7.2", None),
            _row("S8.1", "untested")
            | {"untested_handling": {"pinning_test": "tests/test_new.py::test_pin"}},
            *size_rows,
        ],
        "not_law": [
            {"adr": 2, "supersession_marker": None},
            {
                "adr": 3,
                "supersession_marker": {
                    "path": "ARCHITECTURE.md",
                    "line": 18,
                    "symbol": "superseded by",
                },
            },
        ],
        "tickets": [_ticket(11, _BLOCKS), _ticket(12, None), decision],
        "dependency_lines": [{"affected_ticket": 4423, "gap_ticket": 11}],
        "counts": {"conforms": 2, "gap": 2, "untested": 3, "not_applicable": 1},
    }


def _by_id(twin: dict[str, Any], row_id: str) -> dict[str, Any]:
    row: dict[str, Any] = next(r for r in twin["rows"] if r["id"] == row_id)
    return row


def _drop_row(twin: dict[str, Any], row_id: str) -> None:
    twin["rows"].remove(_by_id(twin, row_id))


def _mix_module(twin: dict[str, Any], *, name_it: bool) -> None:
    """Turn S7.6 into a gap whose only assessed module mixes concerns."""
    row = _by_id(twin, "S7.6")
    row["module_assessments"][0]["mixes_unrelated_concerns"] = True
    row["verdict"], row["untested_handling"] = "gap", None
    row["gap"] = _gap(_DECISION_TICKET)
    row["gap"]["summary"] = "src/seam.py mixes" if name_it else "a module mixes"
    twin["counts"] |= {"gap": 3, "untested": 2}


def _fail_condition(twin: dict[str, Any], *affects: int) -> None:
    """Record that the #2525 condition does not hold, reclassified to match."""
    ticket = twin["tickets"][2]
    ticket["condition"], ticket["class"] = {"holds": False}, _BLOCKS
    _by_id(twin, "S7.1")["gap"] = _gap(_DECISION_TICKET, *affects)
    twin["dependency_lines"] += [
        {"affected_ticket": n, "gap_ticket": _DECISION_TICKET} for n in affects
    ]


type _Mutation = Callable[[dict[str, Any]], object]


def _set(row_id: str, **fields: object) -> _Mutation:
    """Return a mutation that overwrites fields of one row."""
    return lambda twin: _by_id(twin, row_id).update(fields)


_STRUCTURAL_CASES: dict[str, tuple[_Mutation, str]] = {
    "adr unclassified": (
        lambda t: _drop_row(t, "ADR-0000"),
        "ADR-0000 is in neither rows nor not_law",
    ),
    "adr classified twice": (
        lambda t: t["rows"].append(_row("ADR-0002")),
        "ADR-0002 is in both rows and not_law",
    ),
    "adr_max": (lambda t: t.update(adr_max=9), "adr_max is not max(adr_numbers)"),
    "s7 item": (lambda t: _drop_row(t, "S7.2"), "S7.2 has no row"),
    "s8 item": (lambda t: _drop_row(t, "S8.1"), "S8.1 has no row"),
    "conforms, no test": (
        _set("ADR-0000", tests=[]),
        "ADR-0000: conforms with no test",
    ),
    "conforms, no enforcement": (
        _set("ADR-0000", enforcement=[]),
        "ADR-0000: conforms with no enforcement point",
    ),
    "conforms on a new test": (
        _set("ADR-0000", tests=[{"node": "tests/test_new.py::test_pin"}]),
        "ADR-0000: conforms names a test this PR adds",
    ),
    "gap, no gap entry": (
        _set("ADR-0001.2", gap=None),
        "ADR-0001.2: gap with no ticket",
    ),
    "gap ticket unlisted": (
        lambda t: _by_id(t, "S7.1")["gap"].update(ticket=99),
        "S7.1: gap ticket is not in tickets",
    ),
    "gap class differs": (
        lambda t: t["tickets"][0].update({"class": _FOLLOW_UP}),
        "ADR-0001.2: gap class differs from its ticket",
    ),
    "gap class invalid": (
        lambda t: _by_id(t, "S7.1")["gap"].update({"class": "later"}),
        "S7.1: invalid gap class",
    ),
    "blocks nothing": (
        lambda t: _by_id(t, "ADR-0001.2")["gap"].update(affects=[]),
        "ADR-0001.2: blocks-2.0 with empty affects",
    ),
    "dependency line missing": (
        lambda t: t["dependency_lines"].clear(),
        "#4423 on #11: 0 dependency lines, expected 1",
    ),
    "dependency line repeated": (
        lambda t: t["dependency_lines"].append(dict(t["dependency_lines"][0])),
        "#4423 on #11: 2 dependency lines, expected 1",
    ),
    "dependency line stray": (
        lambda t: t["dependency_lines"].append(
            {"affected_ticket": 22, "gap_ticket": _DECISION_TICKET}
        ),
        "#22 on #2525: 1 dependency lines, expected 0",
    ),
    "untested, unhandled": (
        _set("S8.1", untested_handling=None),
        "S8.1: untested with neither ticket nor pinning test",
    ),
    "untested ticket unlisted": (
        _set("S8.1", untested_handling={"ticket": 99}),
        "S8.1: untested ticket is not in tickets",
    ),
    "size gap, none mixing": (
        _set("S7.6", verdict="gap", gap=_gap(_DECISION_TICKET), untested_handling=None),
        "S7.6: module-size verdict contradicts its assessments",
    ),
    "size not a gap, one mixing": (
        lambda t: _by_id(t, "S7.6")["module_assessments"][0].update(
            mixes_unrelated_concerns=True
        ),
        "S7.6: module-size verdict contradicts its assessments",
    ),
    "size row, no assessments": (
        lambda t: _by_id(t, "S7.6").pop("module_assessments"),
        "S7.6: module_assessments belong to the module-size rows",
    ),
    "assessments elsewhere": (
        _set("S8.1", module_assessments=[_ASSESSMENT]),
        "S8.1: module_assessments belong to the module-size rows",
    ),
    "assessment, no basis": (
        lambda t: _by_id(t, "S8.6")["module_assessments"][0].update(basis=" "),
        "S8.6: src/seam.py has no cohesion basis",
    ),
    "mixing module unnamed": (
        lambda t: _mix_module(t, name_it=False),
        "S7.6: gap summary does not name src/seam.py",
    ),
    "not applicable, no reason": (
        _set("S7.2", applies_basis=""),
        "S7.2: applies is false with no reason",
    ),
    "not applicable, a verdict": (
        _set("S7.2", verdict="conforms"),
        "S7.2: a verdict on a row that does not apply",
    ),
    "stale gap": (
        _set("ADR-0000", gap=_gap(11, _DECISION_CHECKED_TICKET)),
        "ADR-0000: gap on a row whose verdict is not gap",
    ),
    "stale untested handling": (
        _set("ADR-0000", untested_handling={"ticket": 12}),
        "ADR-0000: untested_handling on a row whose verdict is not untested",
    ),
    "area uncovered": (
        lambda t: [
            r.update(paths=[p for p in r["paths"] if p != "gate_recipes"])
            for r in t["rows"]
            if r["applies"]
        ],
        "gate_recipes: no applicable row",
    ),
    "area map": (
        lambda t: t["path_areas"].pop("gate_recipes"),
        "path_areas keys differ from the nine audited areas",
    ),
    "short sha": (
        lambda t: t.update(audited_commit="a" * 39),
        "audited_commit is not a 40-hex sha",
    ),
    "duplicate id": (
        lambda t: t["rows"].append(_row("ADR-0000")),
        "ADR-0000: duplicate row id",
    ),
    "malformed id": (
        lambda t: t["rows"].append(_row("ADR-19")),
        "ADR-19: malformed row id",
    ),
    "unknown verdict": (
        _set("ADR-0000", verdict="fine"),
        "ADR-0000: verdict outside the vocabulary",
    ),
    "draft ticket": (
        lambda t: t["tickets"][1].update(number=None),
        "ticket 't12' has no number",
    ),
    "no decision ticket": (lambda t: t["tickets"].pop(), "#2525: condition is missing"),
    "no condition": (
        lambda t: t["tickets"][2].update(condition=None),
        "#2525: condition is missing",
    ),
    "condition holds but blocks": (
        lambda t: t["tickets"][2].update({"class": _BLOCKS}),
        "#2525: class contradicts its condition",
    ),
    "condition fails but follows up": (
        lambda t: t["tickets"][2].update(condition={"holds": False}),
        "#2525: class contradicts its condition",
    ),
    "condition fails, wrong ticket": (
        lambda t: _fail_condition(t, 21),
        "#2525: must affect #4423",
    ),
    "counts": (lambda t: t["counts"].update(gap=0), "counts disagree with the rows"),
}

_LIVE_CASES: dict[str, tuple[_Mutation, str]] = {
    "proposed adr in rows": (
        lambda t: t["rows"].append(_row("ADR-0002")),
        "ADR-0002: has a row but is not law",
    ),
    "superseded adr in rows": (
        lambda t: t["rows"].append(_row("ADR-0003")),
        "ADR-0003: has a row but is not law",
    ),
    "law listed as not law": (
        lambda t: t["not_law"].append({"adr": 0, "supersession_marker": None}),
        "ADR-0000: is law but listed in not_law",
    ),
    "adr numbering": (
        lambda t: t.update(adr_numbers=[0, 1, 2]),
        "adr_numbers differ from the tree",
    ),
    "item numbering": (
        lambda t: t["architecture"].update(s8_absent=[]),
        "architecture numbering differs from the tree",
    ),
    "missing file": (
        lambda t: _by_id(t, "ADR-0000")["enforcement"][0].update(path="src/no.py"),
        "ADR-0000: src/no.py does not exist",
    ),
    "line past the end": (
        lambda t: _by_id(t, "ADR-0000")["enforcement"][0].update(line=3),
        "ADR-0000: src/seam.py:3 is out of range",
    ),
    "line zero": (
        lambda t: _by_id(t, "ADR-0000")["enforcement"][0].update(line=0),
        "ADR-0000: src/seam.py:0 is out of range",
    ),
    "symbol absent": (
        lambda t: _by_id(t, "ADR-0000")["enforcement"][0].update(symbol="gone"),
        "ADR-0000: gone is not in src/seam.py",
    ),
    "supersession marker": (
        lambda t: t["not_law"][1]["supersession_marker"].update(symbol="gone"),
        "ADR-0003: gone is not in ARCHITECTURE.md",
    ),
    "pinning test": (
        _set(
            "S8.1",
            untested_handling={"pinning_test": "tests/test_new.py::test_gone"},
        ),
        "S8.1: pinning test tests/test_new.py::test_gone does not exist",
    ),
    "assessed module": (
        lambda t: _by_id(t, "S7.6")["module_assessments"][0].update(path="src/no.py"),
        "S7.6: assessed module src/no.py does not exist",
    ),
}

_BAD_NODES = (
    "tests/test_seam.py",
    "tests/test_no.py::TestSeam::test_seam",
    "tests/test_seam.py::TestSeam::test_gone",
    "tests/test_seam.py::test_seam",
)


class TestValidatorRejects:
    """Each rule, broken once on a repo whose numbering is not the real one's."""

    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        files = {
            "ARCHITECTURE.md": _FAKE_ARCHITECTURE,
            "src/seam.py": "def seam() -> None:\n    ...\n",
            "tests/test_seam.py": _FAKE_TEST,
            "tests/test_new.py": "def test_pin() -> None: ...\n",
            "docs/adr/README.md": "index",
        }
        for name, status in _FAKE_ADRS.items():
            files[f"docs/adr/{name}"] = f"# T\n\n**Status:** {status}\n"
        for name, text in files.items():
            path = tmp_path / "repo" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return tmp_path / "repo"

    def test_a_valid_twin_has_no_problem(self, repo: Path) -> None:
        """Also the positive cases: a suffixed ``Accepted`` is law, and an
        ``untested`` module-size row with no mixing module is consistent."""
        twin = _valid_twin()

        assert structural_problems(twin) == []
        assert live_problems(twin, repo) == []

    @pytest.mark.parametrize("case", _STRUCTURAL_CASES)
    def test_structural(self, case: str) -> None:
        mutate, problem = _STRUCTURAL_CASES[case]
        twin = _valid_twin()
        mutate(twin)

        assert problem in structural_problems(twin)

    def test_a_named_mixing_module_is_a_consistent_gap(self) -> None:
        twin = _valid_twin()
        _mix_module(twin, name_it=True)

        assert structural_problems(twin) == []

    def test_a_failed_condition_that_blocks_its_ticket_is_consistent(self) -> None:
        twin = _valid_twin()
        _fail_condition(twin, _DECISION_CHECKED_TICKET)

        assert structural_problems(twin) == []

    @pytest.mark.parametrize("case", _LIVE_CASES)
    def test_live(self, case: str, repo: Path) -> None:
        mutate, problem = _LIVE_CASES[case]
        twin = _valid_twin()
        mutate(twin)

        assert problem in live_problems(twin, repo)

    @pytest.mark.parametrize("node", _BAD_NODES)
    def test_live_test_node(self, node: str, repo: Path) -> None:
        twin = _valid_twin()
        _by_id(twin, "ADR-0000")["tests"][0]["node"] = node

        assert live_problems(twin, repo) == [f"ADR-0000: test {node} does not exist"]

    @pytest.mark.parametrize("status", ["accepted", ""])
    def test_live_unknown_status(self, status: str, repo: Path) -> None:
        """Compared case-sensitively; a missing status line is unknown too."""
        text = f"**Status:** {status}\n" if status else "no status line\n"
        (repo / "docs/adr/0000-a.md").write_text(text, encoding="utf-8")

        assert live_problems(_valid_twin(), repo) == [
            f"ADR-0000: unknown status {status!r}",
            "ADR-0000: has a row but is not law",
        ]

    def test_live_deferred_adr_in_rows(self, repo: Path) -> None:
        (repo / "docs/adr/0000-a.md").write_text("**Status:** Deferred\n")

        assert live_problems(_valid_twin(), repo) == [
            "ADR-0000: has a row but is not law"
        ]

    def test_newer_items_are_ignored_only_after_the_audited_commit(
        self, repo: Path
    ) -> None:
        (repo / "docs/adr/0004-e.md").write_text("**Status:** Accepted\n")
        newer = _FAKE_ARCHITECTURE.replace(
            "\n## §8 Anti-patterns", "7. New.\n\n## §8 Anti-patterns"
        ).replace("\n## Reference Table", "7. Not new.\n\n## Reference Table")
        (repo / "ARCHITECTURE.md").write_text(newer, encoding="utf-8")
        twin = _valid_twin()
        twin["not_law"][1]["supersession_marker"]["line"] = 20

        assert live_problems(twin, repo, at_audited_commit=False) == []
        assert live_problems(twin, repo) == [
            "adr_numbers differ from the tree",
            "architecture numbering differs from the tree",
        ]

    def test_an_added_pinning_file_may_be_absent_only_at_the_audited_commit(
        self, repo: Path
    ) -> None:
        (repo / "tests/test_new.py").unlink()

        assert live_problems(_valid_twin(), repo) == []
        assert live_problems(_valid_twin(), repo, at_audited_commit=False) == [
            "S8.1: pinning test tests/test_new.py::test_pin does not exist"
        ]

    def test_a_removed_adr_is_reported_after_the_audited_commit(
        self, repo: Path
    ) -> None:
        (repo / "docs/adr/0002-c.md").unlink()

        assert live_problems(_valid_twin(), repo, at_audited_commit=False) == [
            "adr_numbers differ from the tree"
        ]


# --- The committed artifacts ---


@pytest.fixture(scope="module")
def twin() -> dict[str, Any]:
    payload = json.loads(_AUDIT_JSON.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


@pytest.fixture(scope="module")
def markdown() -> str:
    return _AUDIT_MD.read_text(encoding="utf-8")


def _section(markdown: str, heading: str) -> str:
    """Return the body of one ``## heading`` section."""
    body = markdown.split(f"\n## {heading}\n", 1)[1]
    return body.split("\n## ", 1)[0]


class TestCommittedTwin:
    def test_has_no_structural_problem(self, twin: dict[str, Any]) -> None:
        assert twin["schema_version"] == 1
        assert structural_problems(twin) == []

    def test_is_written_canonically(self, twin: dict[str, Any]) -> None:
        canonical = json.dumps(twin, indent=2, sort_keys=True, ensure_ascii=False)

        assert _AUDIT_JSON.read_text(encoding="utf-8") == canonical + "\n"

    def test_proposed_deferred_and_superseded_adrs_are_not_law(
        self, twin: dict[str, Any]
    ) -> None:
        outside = {7, 8, 10}

        assert outside <= _not_law_numbers(twin)
        assert not outside & {_row_adr(row) for row in twin["rows"]}
        assert not any(entry["counted_as_law"] for entry in twin["not_law"])

    def test_the_two_known_violations_are_gaps(self, twin: dict[str, Any]) -> None:
        gaps = {
            row["gap"]["ticket"]: row["gap"]
            for row in twin["rows"]
            if row["verdict"] == "gap"
        }

        assert {4230, _DECISION_TICKET} <= set(gaps)
        assert gaps[4230]["class"] == _BLOCKS
        assert {4420, 4423} <= set(gaps[4230]["affects"])


class TestCommittedMarkdown:
    def test_verdict_table_matches_the_twin(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        cells = [
            [cell.strip() for cell in line.strip("|").split("|")]
            for line in _section(markdown, "Verdict table").splitlines()
            if line.startswith("| ")
        ]
        found = [(c[0], c[5]) for c in cells if _ROW_ID_RE.fullmatch(c[0])]

        assert found == [(r["id"], r["verdict"] or "n/a") for r in twin["rows"]]

    def test_names_the_commit_and_the_method(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        assert twin["audited_commit"] in markdown
        assert _section(markdown, "Method").strip()

    def test_lists_the_same_adrs_as_not_law(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        listed = re.findall(
            r"^- ADR-(\d{4})", _section(markdown, "Not counted as law"), re.MULTILINE
        )

        assert {int(number) for number in listed} == _not_law_numbers(twin)

    def test_quotes_each_dependency_and_the_checked_acceptance_line(
        self, twin: dict[str, Any], markdown: str
    ) -> None:
        condition = next(
            t["condition"] for t in twin["tickets"] if t["number"] == _DECISION_TICKET
        )
        wanted = [line["line"] for line in twin["dependency_lines"]]

        assert wanted
        for text in [*wanted, condition["acceptance_line"]]:
            assert text in markdown


# A path is absolute when the slash opens a word: `src/cw` and `§7/§8` are not.
_PRIVATE_RE = re.compile(
    r"/home/|/Users/|~/|@"
    r"|\b(?:ghp_|github_pat_|sk-)"
    r"|(?:^|[\s`'\"(=])/[A-Za-z]"
)
_URL_RE = re.compile(r"https?://\S+")
_ISSUE_URL_RE = re.compile(
    r"https://github\.com/mattwwarren/claude-workspace/issues/\d+"
)


def _private_parts(text: str) -> list[str]:
    urls = [u for u in _URL_RE.findall(text) if not _ISSUE_URL_RE.match(u)]
    return urls + _PRIVATE_RE.findall(_URL_RE.sub("", text))


class TestPrivacyPattern:
    @pytest.mark.parametrize(
        "text",
        [
            "/home/x",
            "see /Users/x",
            "in ~/notes",
            "a@b.example",
            "ghp_abc",
            "github_pat_abc",
            "key sk-abc",
            "run /etc/thing",
            "https://example.com/x",
        ],
    )
    def test_flags(self, text: str) -> None:
        assert _private_parts(text)

    @pytest.mark.parametrize(
        "text",
        [
            "under ~1000 lines",
            "src/cw/config.py:433",
            "task-join and risk-free",
            "§7/§8, git/gh/claude",
            "https://github.com/mattwwarren/claude-workspace/issues/4230",
        ],
    )
    def test_allows(self, text: str) -> None:
        assert _private_parts(text) == []


class TestPrivacy:
    def test_twin(self, twin: dict[str, Any]) -> None:
        assert [s for s in json_strings(twin) if _private_parts(s)] == []

    def test_markdown(self, markdown: str) -> None:
        assert [s for s in markdown.splitlines() if _private_parts(s)] == []
