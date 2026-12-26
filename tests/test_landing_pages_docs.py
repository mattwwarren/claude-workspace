"""Pin the docs index, the pages split out of the README and CONTRIBUTING (#4583)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path, PurePosixPath

import pytest
from scripts import inventory_cw_usage as inv
from scripts.probe_harness_audit import scan_private

from tests._shared.doc_text import flatten, headings, read_doc, section
from tests._shared.workflow_text import _bash_fences

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOCS = _REPO_ROOT / "docs"
_INDEX = _DOCS / "README.md"
_CONTRIBUTING = _REPO_ROOT / "CONTRIBUTING.md"

_AGENT_GROUP = "## Agent-facing contracts"
_RECORDS_GROUP = "## Records"
_GROUPS = [
    "## Use cw",
    "## Run a queue",
    "## Develop and release cw",
    _AGENT_GROUP,
    _RECORDS_GROUP,
]
_LINK = re.compile(r"\]\(([^)\s#]+)")
_DATED_NAME = re.compile(r"\d{4}-\d{2}")
_RECORD_DIRS = {"spikes", "superpowers"}
_MIN_RECORDS = 20


def _linked(text: str) -> set[str]:
    """Each link target in *text*, normalized, without its anchor."""
    return {os.path.normpath(target) for target in _LINK.findall(text)}


def _tracked_docs(listing: str) -> set[str]:
    """Each path in ``git ls-files -z -- docs`` output, relative to ``docs/``."""
    return {
        PurePosixPath(entry).relative_to("docs").as_posix()
        for entry in listing.split("\0")
        if entry
    }


# The static raw-git scan exempts a launch only inside a function that carries
# the marker, so the helper carries it as well as each test that calls it.
@pytest.mark.raw_git_allowed  # reads this checkout's index, outside the sandbox
def _docs_files() -> set[str]:
    """Every file git tracks under ``docs/`` except the index, relative to it.

    The filesystem is not the source: an ignored or untracked local file
    (``docs/handoffs/``, a ``.DS_Store``, an editor swap file) is not a page.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "docs"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    return _tracked_docs(listed.stdout) - {"README.md"}


def _commands(blocks: list[str]) -> list[str]:
    """Each line of *blocks* that is not blank or a comment."""
    return [
        line
        for line in "\n".join(blocks).splitlines()
        if line.strip() and not line.startswith("#")
    ]


def test_doc_text_skips_fenced_headings_and_ends_at_the_next_section() -> None:
    page = (
        "# Page\n\n## One\n\nfirst\n  line\n\n"
        "```bash\n## no\n```\n### Sub\n\n## Two\nx\n"
    )
    assert headings(page, 2) == ["## One", "## Two"]
    body = section(page, "## One")
    assert "first line" in flatten(body)
    assert "## Two" not in body


def test_doc_text_section_refuses_a_missing_heading() -> None:
    with pytest.raises(AssertionError, match="no section '## Gone'"):
        section("# Page\n\n## One\n\nbody\n", "## Gone")


def test_commands_drops_only_blank_and_comment_lines() -> None:
    assert _commands(["# note\nuv sync\n", "uv run # kept"]) == [
        "uv sync",
        "uv run # kept",
    ]


def test_tracked_docs_reads_a_nul_separated_listing() -> None:
    listing = "docs/README.md\0docs/adr/0001-x.md\0docs/a b.json\0"
    assert _tracked_docs(listing) == {"README.md", "adr/0001-x.md", "a b.json"}
    assert _tracked_docs("") == set()


@pytest.mark.raw_git_allowed  # reads this checkout's index, outside the sandbox
def test_docs_files_holds_tracked_files_only() -> None:
    files = _docs_files()
    # Local-only files are not pages: ``.gitignore`` names ``docs/handoffs/``,
    # and a dotfile such as ``.DS_Store`` or an editor swap file is untracked.
    assert [rel for rel in files if rel.startswith("handoffs/")] == []
    assert [
        rel for rel in files if any(part.startswith(".") for part in Path(rel).parts)
    ] == []
    assert "README.md" not in files
    assert "dispatch-runbook.md" in files


@pytest.mark.raw_git_allowed  # reads this checkout's index, outside the sandbox
def test_docs_index_lists_every_file_under_docs() -> None:
    listed = _linked(read_doc(_INDEX))
    # Floor: the scan cannot pass vacuously.
    assert {
        "dispatch-runbook.md",
        "adr/0028-one-dispatcher-per-state-directory.md",
        "spikes/claude-bg-wakeup-drop-findings.md",
    } <= _docs_files()
    assert sorted(_docs_files() - listed) == []


def test_docs_index_groups_are_the_five_audiences_in_order() -> None:
    assert headings(read_doc(_INDEX), 2) == _GROUPS


def test_agent_group_says_who_it_is_for() -> None:
    group = section(read_doc(_INDEX), _AGENT_GROUP)
    assert (
        "These files are written for agents. A person does not need them."
    ) in flatten(group)
    for target in (
        "../CLAUDE.md",
        "../AGENTS.md",
        "headless-contract.md",
        "event-channel-wire-contract.md",
        "../.claude/skills/",
        "../.claude/commands/",
    ):
        assert f"]({target})" in group


def test_records_group_says_it_is_history() -> None:
    group = section(read_doc(_INDEX), _RECORDS_GROUP)
    assert "These pages are history, not instructions." in flatten(group)


@pytest.mark.raw_git_allowed  # reads this checkout's index, outside the sandbox
def test_dated_records_are_in_the_records_group() -> None:
    records = {
        rel
        for rel in _docs_files()
        if _DATED_NAME.search(Path(rel).name) or Path(rel).parts[0] in _RECORD_DIRS
    }
    # Floor: the scan cannot pass vacuously.
    assert len(records) >= _MIN_RECORDS
    assert "spikes/claude-bg-wakeup-drop-findings.md" in records
    listed = _linked(section(read_doc(_INDEX), _RECORDS_GROUP))
    assert sorted(records - listed) == []


def test_contributing_reaches_a_passing_test_run() -> None:
    text = read_doc(_CONTRIBUTING)
    gates = read_doc(_REPO_ROOT / "CLAUDE.md")
    blocks = _bash_fences(text)
    assert blocks
    commands = _commands(blocks)
    assert [line for line in commands if line not in gates] == []
    for command in (
        "uv sync --locked --dev --extra mcp",
        "uv run pre-commit install --hook-type pre-commit",
        "uv run ruff check src/ tests/",
        "uv run ruff format --check src/ tests/",
        "uv run mypy --strict src/",
        "uv run --extra mcp pytest tests/ -n logical -m 'not integration'",
    ):
        assert command in commands


def test_contributing_points_at_the_owning_pages() -> None:
    text = read_doc(_CONTRIBUTING)
    for target in (
        "CLAUDE.md#quality-gates",
        "AGENTS.md",
        "docs/INSTALL.md#for-development",
    ):
        assert f"]({target})" in text
    # A pointer to the docs index only: no internal dispatch behavior.
    assert "dispatch-runbook" not in text


def test_new_pages_are_in_the_operator_docs_check() -> None:
    assert "docs/work-one-issue.md" in inv.STRICT_PAGES
    assert {
        "docs/how-cw-splits-a-ticket.md",
        "docs/README.md",
        "CONTRIBUTING.md",
    } <= set(inv.LINKED_PAGES)


@pytest.mark.parametrize(
    "relpath",
    [
        "README.md",
        "docs/README.md",
        "docs/work-one-issue.md",
        "docs/how-cw-splits-a-ticket.md",
        "CONTRIBUTING.md",
    ],
)
def test_new_pages_hold_no_private_data(relpath: str) -> None:
    assert scan_private(read_doc(_REPO_ROOT / relpath)) == []


@pytest.mark.parametrize(
    ("relpath", "phrases"),
    [
        (
            "work-one-issue.md",
            ("**1. Register the repository.**", "cw guided status 123 -c demo"),
        ),
        ("how-cw-splits-a-ticket.md", ("Stage 5: CI Wait",)),
    ],
)
def test_moved_sections_left_the_readme_whole(
    relpath: str, phrases: tuple[str, ...]
) -> None:
    text = read_doc(_DOCS / relpath)
    for phrase in phrases:
        assert phrase in text
