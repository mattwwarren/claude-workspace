"""Pin what the RFC 0026 A4 rehearsal report may claim (#4426).

The rehearsal is manual evidence, so no test here can prove that a command was
run. What is pinned is that every path has one outcome, that an outcome other
than ``untested`` cites a recorded command with its exit code and output, and
that the recommendation cannot say ``GO`` while any path is not ``worked``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from scripts.probe_harness_audit import scan_private

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOC = _REPO_ROOT / "docs" / "rfc-0026-a4-release-rehearsal-2026-12.md"

_MATRIX_COLUMNS = ["Id", "Path", "Run by", "Outcome", "Evidence or steps owed"]
_ACCEPTANCE_COLUMNS = ["Acceptance item", "Status", "Met by the worker run", "Open"]
_CELLS = [
    "fresh-wheel",
    "fresh-clone",
    "one-issue-commands",
    "one-issue-live",
    "queue-commands",
    "queue-live-tick",
    "connected-config",
    "connected-live-delivery",
    "mixed-config",
    "mixed-live-dispatch",
    "return-to-guided-commands",
    "return-to-guided-live",
    "upgrade-1.132.1",
    "upgrade-1.0.0",
    "rollback-1.133.0",
    "rollback-1.132.1",
    "rollback-1.0.0",
    "deps-drift",
    "changelog-sync",
    "shipped-pr-freeze-repair",
]
_OUTCOMES = {"worked", "attempted_failed", "unsupported", "untested"}
_RUNNERS = {"worker", "isolated host"}
_STATUSES = {"met", "partly met", "open"}
_REQUIRED_ISSUES = ("#4421", "#4422", "#4449")

_COMMAND = re.compile(r"`(?:cw|claude|codex|gh|kill|uv|/)[^`]+`")
_ISSUE = re.compile(r"#\d+")
_REF = re.compile(r"\bE\d+\b")
_EVIDENCE_HEADING = re.compile(r"^### (E\d+)\b.*\n", re.MULTILINE)
# The version that ran, which for a fixture or a rollback is not the candidate.
_STAMP = re.compile(
    r"^run \d{4}-\d{2}-\d{2}, cw v(?:1\.0\.0|1\.132\.1|1\.133\.0|1\.136\.0)$",
    re.MULTILINE,
)
_BLOCK_PARTS = {
    "no stamp": _STAMP,
    "no command": re.compile(r"^```sh\n(?!```)", re.MULTILINE),
    "no exit code": re.compile(r"^exit: \d+", re.MULTILINE),
    "no output": re.compile(r"^```text\n(?!```)", re.MULTILINE),
}
# These reach claude or gh. A block says which was stubbed, or "none" for a run
# against the real tools, which cannot show a stub's output.
_STUB_TOOL = re.compile(
    r"^cw (?:doctor|guided (?:status|undo)|dev-queue run)\b"
    r"|prep_pr_finalize\.py check-(?:automerge|merge)-allowed\b",
    re.MULTILINE,
)
_STUB_LABEL = re.compile(r"^stubbed: (claude|gh|none)\b", re.MULTILINE)


def _text() -> str:
    return _DOC.read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    return text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


def _table(text: str, heading: str, columns: list[str]) -> list[dict[str, str]]:
    """The one table under *heading*, as a dict per row keyed by *columns*."""
    lines = [ln for ln in _section(text, heading).splitlines() if ln.startswith("|")]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    assert rows[0] == columns
    return [dict(zip(columns, row, strict=True)) for row in rows[2:]]


def _evidence(text: str) -> dict[str, str]:
    """Each ``### E<n>`` block's body, keyed by its id."""
    parts = _EVIDENCE_HEADING.split(_section(text, "Evidence"))
    ids = parts[1::2]
    assert len(ids) == len(set(ids)), "duplicate evidence id"
    return dict(zip(ids, parts[2::2], strict=True))


def _block_problems(block: str) -> list[str]:
    """What an evidence block lacks."""
    problems = [name for name, part in _BLOCK_PARTS.items() if not part.search(block)]
    label = _STUB_LABEL.search(block)
    stub_output = "a4-stub" in block
    if (stub_output and (not label or label[1] == "none")) or (
        _STUB_TOOL.search(block) and not label
    ):
        problems.append("unlabelled stub")
    return problems


def _row_problems(row: dict[str, str], evidence: dict[str, str]) -> list[str]:
    """What is wrong with *row*'s claim."""
    outcome = row["Outcome"]
    cell = row["Evidence or steps owed"]
    if outcome not in _OUTCOMES:
        return ["unknown outcome"]
    problems = [] if row["Run by"] in _RUNNERS else ["unknown runner"]
    if outcome == "untested":
        return problems + ([] if _COMMAND.search(cell) else ["names no command"])
    refs = _REF.findall(cell)
    if not refs:
        problems.append("cites no evidence")
    problems += [f"{ref} is missing" for ref in refs if ref not in evidence]
    if outcome == "attempted_failed" and not _ISSUE.search(cell):
        problems.append("links no issue")
    return problems


def _recommendation_problems(section: str, outcomes: list[str]) -> list[str]:
    """What is wrong with the go or no-go *section*, given every cell's outcome."""
    verdict = re.match(r"\s*\**(NO-GO|GO)\b", section)
    problems = [] if verdict else ["no verdict"]
    if verdict and verdict[1] == "GO" and set(outcomes) != {"worked"}:
        problems.append("GO with a cell that is not worked")
    problems += [
        f"{issue} not named"
        for issue in _REQUIRED_ISSUES
        if not re.search(rf"{issue}\b", section)
    ]
    return problems


def test_matrix_has_every_cell_exactly_once() -> None:
    rows = _table(_text(), "Matrix", _MATRIX_COLUMNS)
    assert sorted(row["Id"] for row in rows) == sorted(_CELLS)


def test_matrix_rows_claim_only_what_they_evidence() -> None:
    text = _text()
    evidence = _evidence(text)
    for row in _table(text, "Matrix", _MATRIX_COLUMNS):
        assert all(row.values()), row
        assert _row_problems(row, evidence) == [], row


def test_every_evidence_block_is_complete() -> None:
    evidence = _evidence(_text())
    assert evidence
    for ref, block in evidence.items():
        assert _block_problems(block) == [], ref


def test_recommendation_follows_the_matrix() -> None:
    text = _text()
    outcomes = [row["Outcome"] for row in _table(text, "Matrix", _MATRIX_COLUMNS)]
    assert _recommendation_problems(_section(text, "Recommendation"), outcomes) == []


def test_acceptance_has_the_three_ticket_items() -> None:
    rows = _table(_text(), "Acceptance", _ACCEPTANCE_COLUMNS)
    assert len(rows) == 3
    assert {row["Status"] for row in rows} <= _STATUSES


def test_document_holds_no_private_data() -> None:
    assert scan_private(_text()) == []


@pytest.mark.parametrize(
    ("runner", "outcome", "cell", "problems"),
    [
        ("worker", "worked", "E1", []),
        ("worker", "attempted_failed", "E1, #4368", []),
        ("worker", "unsupported", "E1", []),
        ("isolated host", "untested", "`cw dev-queue run --once`", []),
        ("worker", "worked", "it went fine", ["cites no evidence"]),
        ("worker", "worked", "E1, E9", ["E9 is missing"]),
        ("worker", "attempted_failed", "E1", ["links no issue"]),
        ("isolated host", "untested", "later", ["names no command"]),
        ("someone", "worked", "E1", ["unknown runner"]),
        ("worker", "probably", "E1", ["unknown outcome"]),
    ],
)
def test_row_rules(runner: str, outcome: str, cell: str, problems: list[str]) -> None:
    row = {"Run by": runner, "Outcome": outcome, "Evidence or steps owed": cell}
    assert _row_problems(row, {"E1": ""}) == problems


_BLOCK = (
    "run 2026-12-25, cw v1.136.0\n\n"
    "```sh\ncw --version\n```\n\nexit: 0\n\n```text\ncw 1.136.0\n```\n"
)


@pytest.mark.parametrize(
    ("old", "new", "problems"),
    [
        ("", "", []),
        ("v1.136.0", "v1.0.0", []),
        ("v1.136.0", "v1.132.1", []),
        ("v1.136.0", "v1.133.0", []),
        ("v1.136.0", "v1.135.0", ["no stamp"]),
        ("cw --version\n", "", ["no command"]),
        ("exit: 0", "it passed", ["no exit code"]),
        ("cw 1.136.0\n", "", ["no output"]),
        ("cw 1.136.0\n", "0.0.0 (a4-stub)\n", ["unlabelled stub"]),
        ("cw --version", "cw guided status 1 -c x", ["unlabelled stub"]),
        ("exit: 0\n\n```text\n", "stubbed: gh\nexit: 0\n\n```text\na4-stub\n", []),
        (
            "exit: 0\n\n```text\n",
            "stubbed: none\nexit: 0\n\n```text\na4-stub\n",
            ["unlabelled stub"],
        ),
        (
            "cw --version\n```\n\n",
            "cw dev-queue run --once -c demo\n```\n\nstubbed: none\n",
            [],
        ),
        ("cw --version", "cw guided undo 1 -c x", ["unlabelled stub"]),
        (
            "cw --version",
            "prep_pr_finalize.py check-automerge-allowed --repo-path r",
            ["unlabelled stub"],
        ),
        (
            "cw --version",
            "python3 ~/prep_pr_finalize.py check-merge-allowed --no-pr",
            ["unlabelled stub"],
        ),
    ],
)
def test_block_rules(old: str, new: str, problems: list[str]) -> None:
    assert _block_problems(_BLOCK.replace(old, new) if old else _BLOCK) == problems


_ISSUES = " ".join(_REQUIRED_ISSUES)


@pytest.mark.parametrize(
    ("section", "outcomes", "problems"),
    [
        (f"**NO-GO.** {_ISSUES}", ["worked", "untested"], []),
        (f"GO. {_ISSUES}", ["worked", "worked"], []),
        (
            f"**GO.** {_ISSUES}",
            ["worked", "untested"],
            ["GO with a cell that is not worked"],
        ),
        (f"Probably. {_ISSUES}", ["worked"], ["no verdict"]),
        ("NO-GO. #4421 #4422", ["untested"], ["#4449 not named"]),
    ],
)
def test_recommendation_rules(
    section: str, outcomes: list[str], problems: list[str]
) -> None:
    assert _recommendation_problems(section, outcomes) == problems


def test_table_rejects_other_columns() -> None:
    text = "\n## T\n| B | A |\n|---|---|\n| 1 | 2 |\n"
    assert _table(text, "T", ["B", "A"]) == [{"B": "1", "A": "2"}]
    with pytest.raises(AssertionError):
        _table(text, "T", ["A", "B"])


def test_evidence_ids_are_unique() -> None:
    text = "\n## Evidence\n### E1: a\nx\n### E2: b\ny\n"
    assert _evidence(text) == {"E1": "x\n", "E2": "y\n"}
    with pytest.raises(AssertionError, match="duplicate evidence id"):
        _evidence(text.replace("E2", "E1"))
