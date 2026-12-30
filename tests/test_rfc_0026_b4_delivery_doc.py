"""Pin the RFC 0026 B4 support matrix: its cells, vocabulary and evidence (#4421).

The operating session fills in live results later, so nothing here requires a
cell to stay ``untested``. What is pinned is that a live outcome cannot be
claimed without live evidence, and that a delivery acknowledgment alone never
counts as ``worked``.
"""

from __future__ import annotations

import re
from itertools import product
from pathlib import Path

import pytest
from scripts.probe_harness_audit import scan_private

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOC = _REPO_ROOT / "docs" / "rfc-0026-b4-operator-delivery-2026-12.md"

_COLUMNS = [
    "Harness",
    "Path",
    "Scenario",
    "Live outcome",
    "Delivery ack",
    "Operator response",
    "Limit by construction",
    "Fallback",
    "Evidence or command to run",
]
_EXIT_CELLS = list(
    product(
        ("Claude Code", "Codex", "OpenCode"),
        ("Agent-issued ticks", "`run` or `serve` in the session", "Supervised `serve`"),
        ("Normal exit", "Unexpected exit"),
    )
)
_DELIVERY_PATHS = (
    # The combination #4031 item 1 doubts.
    ("Claude Code", "`claude --bg` plus development channel"),
    ("Claude Code", "Interactive attach to `cw-operator`"),
    ("Claude Code", "Plugin monitor"),
    ("Claude Code", "Monitor-tool watch"),
    ("Claude Code", "`cw-pr-events`"),
    ("Codex", "Codex watch"),
    ("OpenCode", "OpenCode watch"),
)
_DELIVERY_SCENARIOS = (
    "Attention page",
    "PR update",
    "Subscriber disconnect and reconnect",
    "Channel-server restart",
    "Dispatch-supervisor restart",
)
_DELIVERY_CELLS = [
    (harness, path, scenario)
    for (harness, path), scenario in product(_DELIVERY_PATHS, _DELIVERY_SCENARIOS)
]
_OUTCOMES = {"worked", "attempted_failed", "unsupported", "untested"}
_COMMAND = re.compile(r"`(?:cw|claude|kill) [^`]+`")
_LIVE_EVIDENCE = re.compile(r"live \d{4}-\d{2}-\d{2}, cw [0-9a-f]{7,40}, \S")
_CITATION = re.compile(r"`((?:src|tests)/[\w/]+\.py)::([\w:]+)`")


def _table(heading: str, columns: list[str]) -> list[dict[str, str]]:
    """The one table under *heading*, as a dict per row keyed by *columns*."""
    body = _DOC.read_text(encoding="utf-8").split(f"\n## {heading}\n", 1)[1]
    section = body.split("\n## ", 1)[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    assert rows[0] == columns
    return [dict(zip(columns, row, strict=True)) for row in rows[2:]]


def _matrix_rows() -> list[dict[str, str]]:
    return _table("Operator-exit matrix", _COLUMNS) + _table(
        "Delivery matrix", _COLUMNS
    )


def _limits() -> dict[str, str]:
    rows = _table("Limits by construction", ["Id", "Limit", "Evidence"])
    limits = {row["Id"]: row["Evidence"] for row in rows}
    assert len(limits) == len(rows)
    return limits


def _problems(row: dict[str, str]) -> list[str]:
    """What is wrong with *row*'s live-outcome claim."""
    outcome = row["Live outcome"]
    ack = row["Delivery ack"]
    response = row["Operator response"]
    evidence = row["Evidence or command to run"]
    if outcome not in _OUTCOMES:
        return ["unknown outcome"]
    if outcome == "untested":
        problems = [] if ack == response == "untested" else ["claims an observation"]
        return problems + ([] if _COMMAND.search(evidence) else ["names no command"])
    problems = [] if _LIVE_EVIDENCE.match(evidence) else ["no live evidence"]
    if not re.match(r"(yes|no|n/a)\b", ack) or not re.match(r"(yes|no)\b", response):
        problems.append("ack or response not recorded")
    if outcome == "worked" and not response.startswith("yes"):
        problems.append("worked without an operator response")
    return problems


@pytest.mark.parametrize(
    ("heading", "cells"),
    [
        ("Operator-exit matrix", _EXIT_CELLS),
        ("Delivery matrix", _DELIVERY_CELLS),
    ],
)
def test_matrix_has_every_cell_exactly_once(
    heading: str, cells: list[tuple[str, str, str]]
) -> None:
    found = [
        (row["Harness"], row["Path"], row["Scenario"])
        for row in _table(heading, _COLUMNS)
    ]
    assert sorted(found) == sorted(cells)


def test_matrix_rows_claim_only_what_they_evidence() -> None:
    for row in _matrix_rows():
        assert all(row.values()), row
        assert _problems(row) == [], row


_LIVE = "live 2026-12-31, cw 31538e76c, Codex 0.179.0, event 1a2b3c4d"


@pytest.mark.parametrize(
    ("outcome", "ack", "response", "evidence", "problems"),
    [
        ("worked", "yes, 12:00Z", "yes, named the alert", _LIVE, []),
        ("worked", "n/a", "yes, result recovered", _LIVE, []),
        ("attempted_failed", "yes, 12:00Z", "no", _LIVE, []),
        ("unsupported", "no", "no", _LIVE, []),
        ("untested", "untested", "untested", "`cw orchestrate watch -c x`", []),
        (
            "worked",
            "yes, 12:00Z",
            "no",
            _LIVE,
            ["worked without an operator response"],
        ),
        ("worked", "yes", "yes", "`cw orchestrate watch`", ["no live evidence"]),
        ("unsupported", "no", "no", "by construction", ["no live evidence"]),
        ("attempted_failed", "yes", "-", _LIVE, ["ack or response not recorded"]),
        ("attempted_failed", "-", "no", _LIVE, ["ack or response not recorded"]),
        ("untested", "yes", "untested", "`cw up x`", ["claims an observation"]),
        ("untested", "untested", "untested", "later", ["names no command"]),
        ("probably", "yes", "yes", _LIVE, ["unknown outcome"]),
    ],
)
def test_row_rules(
    outcome: str, ack: str, response: str, evidence: str, problems: list[str]
) -> None:
    row = {
        "Live outcome": outcome,
        "Delivery ack": ack,
        "Operator response": response,
        "Evidence or command to run": evidence,
    }
    assert _problems(row) == problems


def test_matrix_limits_name_a_listed_limit() -> None:
    limits = _limits()
    for row in _matrix_rows():
        cell = row["Limit by construction"]
        if cell != "none known":
            assert set(cell.split(", ")) <= set(limits), row


def test_every_limit_cites_code_or_a_test() -> None:
    for limit, evidence in _limits().items():
        assert _CITATION.search(evidence), limit


def test_every_citation_resolves() -> None:
    citations = _CITATION.findall(_DOC.read_text(encoding="utf-8"))
    assert citations
    for path, node in citations:
        source = (_REPO_ROOT / path).read_text(encoding="utf-8")
        for name in node.split("::"):
            defined = rf"^\s*(?:(?:async )?def|class) {name}\b|^{name}\b[^=\n]*="
            assert re.search(defined, source, re.MULTILINE), f"{path}::{node}"


def test_document_holds_no_private_data() -> None:
    assert scan_private(_DOC.read_text(encoding="utf-8")) == []
