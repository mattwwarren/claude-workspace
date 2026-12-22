"""Pin the RFC 0026 S1 harness audit document's structure and evidence (#4417).

Nothing here launches a harness. The drift pin re-runs the cw readers over the
synthetic fixture, built through the sandboxed git runner, and compares the
result with the block committed in the document.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from scripts import probe_harness_audit as probe

from tests._shared.git_repos import git_in

if TYPE_CHECKING:
    from collections.abc import Callable

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOC = _REPO_ROOT / "docs" / "rfc-0026-s1-harness-audit-2026-12.md"

_HARNESSES = ("Claude Code", "Codex", "OpenCode")
_CAPABILITIES = (
    "Skill discovery",
    "Stage invocation",
    "Permissions",
    "Model settings",
    "Workspace isolation",
    "Notifications",
)
_MATRIX_COLUMNS = [
    "Capability",
    "Harness",
    "Version",
    "Fixture",
    "Observed result",
    "Missing capability",
    "Evidence kind",
    "Outcome",
    "Dependency",
]
_RULE_COLUMNS = [
    "Source",
    "Placement",
    "Reached",
    "Source revision",
    "Omitted",
    "Duplicated",
    "Evidence kind",
]
_EVIDENCE_KINDS = {
    "observed",
    "model-reported",
    "cw-declared",
    "documented-only",
    "untested",
}
_OUTCOMES = {"worked", "attempted_failed", "untested"}
# What an untested cell may name as the command that would test it.
_TEST_COMMANDS = (
    "opencode run",
    "codex exec",
    "cw orchestrate watch",
    "cw orchestrator-start",
)
_DEPENDENCIES = {"documented", "undocumented"}
_SOURCE_LABELS = {
    "REVIEW.md": "review_md",
    "AGENTS.md": "agents_md",
    "review-extras": "review_extras",
    "agent spec": "agent_spec",
    "fallback switch": "agent_spec_fallback_switch",
    "CLAUDE.md Quality Gates": "claude_md_quality_gates",
    "Ruff settings": "ruff_settings",
}
_PLACEMENT_LABELS = {
    "root": "root",
    "nested": "nested",
    "PR-edited": "pr_edited",
    "conflicting": "conflicting",
}


def _text() -> str:
    return _DOC.read_text(encoding="utf-8")


def _section(heading: str) -> str:
    """The body under *heading* (``## x`` or ``### x``) up to a peer heading."""
    level = heading.split(" ", 1)[0]
    body = _text().split(f"\n{heading}\n", 1)[1]
    return re.split(rf"\n#{{2,{len(level)}}} ", body, maxsplit=1)[0]


def _table(heading: str, columns: list[str]) -> list[dict[str, str]]:
    """The one table under *heading*, as a dict per row keyed by *columns*."""
    lines = [line for line in _section(heading).splitlines() if line.startswith("|")]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    assert rows[0] == columns
    return [dict(zip(columns, row, strict=True)) for row in rows[2:]]


def _matrix() -> list[dict[str, str]]:
    return _table("## Capability matrix", _MATRIX_COLUMNS)


def _rules(harness: str) -> list[dict[str, str]]:
    return _table(f"### {harness} rule discovery", _RULE_COLUMNS)


def test_matrix_covers_every_capability_on_every_harness_once() -> None:
    cells = [(row["Capability"], row["Harness"]) for row in _matrix()]
    assert sorted(cells) == sorted((c, h) for c in _CAPABILITIES for h in _HARNESSES)


def test_matrix_cells_are_filled_and_use_the_closed_vocabularies() -> None:
    for row in _matrix():
        assert all(row.values()), row
        assert row["Evidence kind"] in _EVIDENCE_KINDS, row
        assert row["Outcome"] in _OUTCOMES, row
        assert row["Dependency"] in _DEPENDENCIES, row


def test_untested_cells_say_so_and_name_the_command() -> None:
    for row in _matrix():
        untested = row["Evidence kind"] == "untested"
        assert (row["Outcome"] == "untested") is untested, row
        if untested:
            assert row["Version"] == "untested", row
            assert row["Observed result"] == "untested", row
            spans = re.findall(r"`([^`]+)`", row["Fixture"])
            assert any(
                span == command or span.startswith(f"{command} ")
                for span in spans
                for command in _TEST_COMMANDS
            ), row
        else:
            assert re.fullmatch(r"\d+\.\d+\.\d+", row["Version"]), row


def _anchor(heading: str) -> str:
    """The anchor GitHub gives *heading*."""
    return re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")


def test_fixture_cell_links_resolve_to_headings() -> None:
    # Drop fenced blocks first: a shell comment there is not a heading.
    prose = re.sub(r"^```.*?^```$", "", _text(), flags=re.MULTILINE | re.DOTALL)
    headings = re.findall(r"^#{1,6} (.+)$", prose, re.MULTILINE)
    anchors = {_anchor(heading) for heading in headings}
    for row in _matrix():
        for target in re.findall(r"\]\(#([^)]*)\)", row["Fixture"]):
            assert target in anchors, row


def test_no_opencode_row_claims_evidence() -> None:
    kinds = {r["Evidence kind"] for r in _matrix() if r["Harness"] == "OpenCode"}
    assert kinds == {"untested"}


@pytest.mark.parametrize("harness", _HARNESSES)
def test_rule_table_covers_every_source_and_placement(harness: str) -> None:
    rows = _rules(harness)
    assert sorted((r["Source"], r["Placement"]) for r in rows) == sorted(
        (s, p) for s in _SOURCE_LABELS for p in _PLACEMENT_LABELS
    )
    for row in rows:
        assert row["Evidence kind"] in _EVIDENCE_KINDS, row
        untested = row["Evidence kind"] == "untested"
        assert (row["Reached"] == "untested") is untested, row
        assert row["Source revision"] in {"base", "branch", "none", "untested"}, row
        assert re.match(r"(yes|no|untested)\b", row["Omitted"]), row
        assert re.match(r"(yes|no|untested)\b", row["Duplicated"]), row


def test_codex_rows_agree_with_the_pinned_reader_result() -> None:
    """The prose table cannot drift from the block for what cw itself inlines."""
    pinned = {(r["source"], r["placement"]): r for r in _committed_result()["readers"]}
    for row in _rules("Codex"):
        source = _SOURCE_LABELS[row["Source"]]
        if source == "agents_md":  # Codex loads this one itself; cw does not.
            continue
        record = pinned[source, _PLACEMENT_LABELS[row["Placement"]]]
        assert row["Reached"].startswith("yes" if record["reached"] else "no"), row
        assert row["Source revision"] == record["revision"], row
        assert row["Omitted"].startswith("yes" if record["omitted"] else "no"), row


def test_every_overlap_names_a_replacement_or_a_requirement() -> None:
    columns = ["Overlap", "cw mechanism", "Verdict", "Regression test"]
    rows = _table("## Overlap", columns)
    assert len(rows) >= 6
    for row in rows:
        assert all(row.values()), row
        assert re.match(
            r"(Native replacement|Remaining CW requirement): \S", row["Verdict"]
        ), row
        tests = re.findall(r"`(tests/[\w/]+\.py)`", row["Regression test"])
        assert tests, row
        for test in tests:
            assert (_REPO_ROOT / test).is_file(), test


def _committed_result() -> probe.ReaderResult:
    match = re.search(
        r"```json\n(.*?)\n```", _section("## Committed reader result"), re.DOTALL
    )
    assert match is not None
    result: probe.ReaderResult = json.loads(match.group(1))
    return result


def test_committed_reader_result_matches_a_fresh_run(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = make_git_repo("audit-doc")
    probe.build_fixture(git_in, repo)
    assert _committed_result() == probe.probe_readers(repo), (
        "re-record the audit; a reader changed: run `uv run python "
        "scripts/probe_harness_audit.py readers`, replace the JSON block in "
        f"{_DOC.name} and correct the rule-discovery tables"
    )


def test_document_holds_no_private_data() -> None:
    text = _text()
    assert probe.scan_private(text) == []
    # Doc-only: no tilde path beyond the harness's own agents directory.
    assert set(re.findall(r"~/[\w./-]+", text)) <= {"~/.claude/agents"}


def test_document_cross_references_the_owning_work() -> None:
    text = " ".join(_text().split())
    assert "RFC 0025 D-3" in text
    assert "#3069 stays open" in text
    assert "B4 #4421" in text
    assert "RFC 0023 #4223" in text


def test_document_states_its_evidence_mode_and_date() -> None:
    scope = _section("## Scope and versions")
    assert "Evidence mode: `hermetic+live`" in scope
    assert "2026-12-21" in scope
