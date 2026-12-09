"""Doc pins for the autofix-only delta round and autofixed fix commits (#3729).

The review stage doc tells the claude-native fix agent to run the repo's
autofix before each commit; the finalize doc widens the conflict-resolution
round's eligibility to plain commits whose tree is the repo's autofix output;
the operator docs, the headless contract, ARCHITECTURE.md, the CHANGELOG and
both commands' ``--help`` say the same.
"""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from cw.cli import main
from tests._shared.workflow_text import _REPO_ROOT, _cmd, _norm, changelog_entry

_REVIEW_BULLET = (
    "   The fix-loop agent's prompt must ALSO instruct: \"Before every commit, run "
    "each `autofix` that `prep_pr_state.py detect-gates` prints, in order, then "
    '`git add` what they changed, so the commit is lint and format clean."'
)
_REVIEW_BEFORE = 'Commands the stage docs prescribe run as written."'
_REVIEW_AFTER = "3b. **Orchestrator fix gate**"

_FINALIZE_NEEDLES = (
    "everything after the last clean round is either default-branch merges (its "
    "`detail` ends `not_textually_clean <sha7>`, exactly one carries a conflict "
    "resolution or a hand edit, and `resolution_files` lists the files that "
    "resolution changed) or plain commits with no merge (`autofix_files` lists the "
    "paths they changed)), do not park yet.",
    "For `autofix_files`, `delta-confirm` accepts only a HEAD whose tree equals the "
    "repo's own autofix output on the clean sha, and reviews just that diff.",
)

_CHANGELOG = (
    "- **An autofix-only commit after a clean review round gets a delta re-review, "
    "and fix commits are lint and format clean (#3729).** `cw review converge "
    "verify-tip` reports `delta_confirm_eligible` with `autofix_files` for plain "
    "commits after the clean round, and `delta-confirm` records a `kind=delta` "
    "round only when HEAD's tree equals the repo's own ruff autofix output on the "
    "clean sha, reading the commands, the `detect-gates` script and the tool config "
    "from the default branch and installing ruff from its `uv.lock`; anything else "
    "is a full round. The codex fix loop runs each gate's declared autofix before "
    "the gate (`autofix_first`), and the claude-native fix agent's prompt now says "
    "to run the repo's autofix before each commit."
)

_RUNBOOK_NEEDLES = (
    "A commit made after the clean round whose tree is exactly the repo's own ruff "
    "autofix output on the clean sha (#3729: `verify-tip` reports "
    "`delta_confirm_eligible: true` with `autofix_files` for plain commits with no "
    "merge, and `delta-confirm` alone proves it) is reviewed the same way over its "
    "clean-to-HEAD diff, as a `kind=delta` round; a head that differs in any byte "
    "gets a full round.",
    "The proof reads its commands, `detect-gates` script and tool config from the "
    "client's default branch, never the branch, and installs ruff with `uv sync "
    "--frozen` from the default branch's `uv.lock`.",
    "Refusals are appended to the one-line refusal as `; autofix: <reason>`: "
    "`trust_unavailable`, `no_autofix_commands`, `unsupported_autofix_command`, "
    "`tool_env_unavailable`, `autofix_unavailable`, `empty_autofix` or "
    "`autofix_mismatch`.",
    "`delta_confirm_eligible: true` or an autofix-only commit",
)

_CONTRACT_NOTE = (
    "**Note (A17 addendum, #3729):** `kind: delta` is also recorded by `cw review "
    "converge delta-confirm` for plain commits after a clean round whose tree "
    "equals the repo's autofix output; `verify-tip` adds the optional "
    "`autofix_files` list beside `delta_confirm_eligible`. A worker still cannot "
    "self-report a delta round through `record-round`. **No version bump** — an "
    "open enum keeps the value and the new key is additive."
)

_ARCHITECTURE_NEEDLES = (
    "(#2980), and plain commits whose tree equals the repo's own autofix output "
    "(#3729, proved by `delta-confirm` in a scratch worktree),",
    "(review engine source, guards, attestation, review configuration, the "
    "autofix-only proof's commands, script and tool config)",
)


def _text(relpath: str) -> str:
    return (_REPO_ROOT / relpath).read_text(encoding="utf-8")


def _help(*command: str) -> str:
    # A wide terminal keeps click from hyphen-wrapping words like "autofix-only".
    result = CliRunner().invoke(
        main,
        ["review", "converge", *command, "--help"],
        terminal_width=10_000,
        max_content_width=10_000,
    )
    assert result.exit_code == 0, result.output
    return _norm(result.output)


def test_the_review_doc_tells_the_fix_agent_to_autofix() -> None:
    content = _cmd("auto-dev-review.md")
    start = content.index(_REVIEW_BEFORE)
    end = content.index(_REVIEW_AFTER, start)

    window = content[start:end]

    assert f"\n\n{_REVIEW_BULLET}\n\n" in window
    assert content.count(_REVIEW_BULLET) == 1


@pytest.mark.parametrize("needle", _FINALIZE_NEEDLES)
def test_the_finalize_doc_widens_the_round(needle: str) -> None:
    assert _cmd("auto-dev-finalize.md").count(needle) == 1


def test_the_finalize_doc_drops_the_resumed_round_aside() -> None:
    assert "(there is no resumed resolution round)" not in _cmd("auto-dev-finalize.md")


def test_the_changelog_entry() -> None:
    assert changelog_entry("autofix-only commit after a clean review round") == (
        _CHANGELOG
    )


@pytest.mark.parametrize("needle", _RUNBOOK_NEEDLES)
def test_the_runbook(needle: str) -> None:
    assert needle in _norm(_text("docs/dispatch-runbook.md"))


def test_the_headless_contract() -> None:
    assert _CONTRACT_NOTE in _norm(_text("docs/headless-contract.md"))


@pytest.mark.parametrize("needle", _ARCHITECTURE_NEEDLES)
def test_architecture(needle: str) -> None:
    assert needle in _norm(_text("ARCHITECTURE.md"))


def test_the_verify_tip_help() -> None:
    text = _help("verify-tip")
    for needle in (
        'Also adds `"delta_confirm_eligible": true` and `"autofix_files": [...]`',
        "This is a git-shape check only: it runs no command and reads no repo "
        "configuration.",
        "`delta-confirm` alone proves that those commits are exactly the repo's "
        "own lint and format autofix output on the last clean sha",
    ):
        assert needle in text, needle


def test_the_delta_confirm_help() -> None:
    text = _help("delta-confirm")
    for needle in (
        "Review only the conflict resolution of a default-branch merge, or an "
        "autofix-only commit (#2980, #3729).",
        "An autofix-only move (plain commits after the clean round whose tree "
        "equals what the repo's own ruff autofix commands produce from the clean "
        "sha) is reviewed the same way over just that diff, as a `delta` round.",
        "`; autofix: <reason>` is appended to that line",
        "(or `autofix_files` for an autofix-only move)",
    ):
        assert needle in text, needle
