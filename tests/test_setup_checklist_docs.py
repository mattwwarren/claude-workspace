"""Doc pins for the setup checklist and the merge rule (ADR-0026, #4419).

A session merges by following a document, so each place that sends one to merge
or arm a PR has to carry the check. Nothing here reads GitHub.
"""

from __future__ import annotations

import re

import pytest

from tests._shared.workflow_text import _REPO_ROOT

_CHECK = "check-merge-allowed --repo-path"
_CWD_WARNING = "in your current directory"
_SETUP = ".claude/commands/setup.md"

#: ``(document, text that opens the direct-merge site)``.
_MERGE_SITES = [
    (".claude/commands/auto-dev-finalize.md", "3. **Enable auto-merge:**"),
    (".claude/commands/auto-dev-finalize.md", "2. Leave open — do not enable"),
    (
        ".claude/commands/auto-dev-finalize-appendix.md",
        '"recovery_hint": "Orchestrator: run `prep_pr_finalize.py arm-automerge',
    ),
    (
        ".claude/commands/auto-dev-finalize-appendix.md",
        "run the gate by hand and merge",
    ),
    (".claude/skills/cw-followup/SKILL.md", "If `pr.auto_merge` is true in the result"),
    (".claude/skills/cw-followup/SKILL.md", "4. **Open the PR yourself**"),
    (".claude/skills/cw-orchestration/SKILL.md", "Do not run `gh pr create`"),
    ("src/cw/data/GUIDE.md", "7. **Salvage** if a worker dies"),
    ("docs/headless-contract.md", "**Resolution:** land or close the PR"),
    ("docs/headless-contract.md", "**A check that never reports.**"),
    ("docs/session-disposition.md", "| `review_pending_approval` |"),
    ("docs/session-disposition.md", "| `merge_pending` |"),
    ("docs/session-disposition.md", "| `merge_gate_blocked` |"),
    ("docs/dispatch-runbook.md", "| `review_pending_approval` |"),
    ("docs/dispatch-runbook.md", "| `merge_pending` |"),
    ("docs/dispatch-runbook.md", "| `merge_gate_blocked` |"),
    ("docs/dispatch-runbook.md", "| `stale_dispatch` |"),
    ("docs/dispatch-runbook.md", "- `merge_gate_blocked` / `stale_dispatch`:"),
    ("docs/dispatch-runbook.md", "4. A mapped check that never reports"),
    ("config/CONFIG_REFERENCE.md", "**A mapped check that never reports**"),
    ("docs/command-reference.md", "| `review_pending_approval` |"),
    ("docs/command-reference.md", "| `merge_gate_blocked` |"),
    ("docs/command-reference.md", "| `stale_dispatch` |"),
]

#: Documents whose ``gh pr merge --auto`` recipes now go through the seam.
_ARM_DOCS = [
    ".claude/commands/auto-dev.md",
    ".claude/commands/auto-dev-finalize.md",
    ".claude/skills/cw-followup/SKILL.md",
    ".claude/skills/cw-orchestration/SKILL.md",
    "docs/headless-contract.md",
    "docs/session-disposition.md",
    "src/cw/data/GUIDE.md",
    "README.md",
    "docs/work-one-issue.md",
    "docs/how-cw-splits-a-ticket.md",
    "docs/command-reference.md",
]


def _read(relpath: str) -> str:
    return (_REPO_ROOT / relpath).read_text(encoding="utf-8")


def _site(relpath: str, anchor: str) -> str:
    """The rest of the paragraph, row or list item that *anchor* opens, unwrapped."""
    text = _read(relpath)
    start = text.index(anchor)
    if text[start] == "|" or anchor.startswith('"'):
        return text[start : text.index("\n", start)]
    end = re.compile(r"\n\s*\n|\n(?:- |\d+\. )").search(text, start)
    return " ".join(text[start : end.start() if end else len(text)].split())


@pytest.mark.parametrize(("relpath", "anchor"), _MERGE_SITES)
def test_direct_merge_site_carries_the_merge_rule(relpath: str, anchor: str) -> None:
    site = _site(relpath, anchor)
    assert _CHECK in site
    assert " --pr <" in site
    assert "prints `true`" in site
    assert "human" in site
    assert _CWD_WARNING in site


def test_ci_evidence_state_entry_carries_the_short_rule() -> None:
    entry = _site(
        ".claude/skills/cw-orchestration/SKILL.md", "**`awaiting_ci_evidence`**"
    )
    assert f"{_CHECK} <PR repo checkout> --pr <n>` and merge only on `true`" in entry


def test_stale_dispatch_state_entry_points_at_the_rule() -> None:
    entry = _site(".claude/skills/cw-orchestration/SKILL.md", "**`stale_dispatch`**")
    assert "merge rule under Do NOT" in entry


def test_merge_gate_blocked_state_entry_points_at_the_rule() -> None:
    entry = _site(
        ".claude/skills/cw-orchestration/SKILL.md", "**`merge_gate_blocked`**"
    )
    assert "merge rule under Do NOT" in entry
    assert "gh pr merge" not in entry


@pytest.mark.parametrize("relpath", _ARM_DOCS)
def test_no_document_recommends_a_direct_auto_merge(relpath: str) -> None:
    text = " ".join(_read(relpath).split())
    for found in re.finditer(r"(?:runs?|\+|via) `gh pr merge --(?:auto|squash)", text):
        pytest.fail(f"{relpath}: {text[found.start() : found.end() + 40]}")


def test_runbook_recipes_arm_through_the_seam() -> None:
    text = _read("docs/dispatch-runbook.md")
    assert "--squash --auto" not in text
    assert "gh pr merge <n> --auto" not in text


@pytest.mark.parametrize(
    "relpath",
    [
        ".claude/commands/auto-dev-finalize.md",
        ".claude/commands/ship-it.md",
        "docs/headless-contract.md",
    ],
)
def test_refusals_do_not_claim_that_no_gh_call_was_made(relpath: str) -> None:
    """The base-ref read is a ``gh pr view``, so only the merge call is ruled out."""
    text = _read(relpath)
    assert "saw `pr.auto_merge: false`; no gh call was made" not in text
    assert "`pr.auto_merge: false` and no gh call was made" not in text
    assert "no `gh` call was made and the stderr names the reason" not in text


def test_shipped_handler_never_arms_a_waiting_pr() -> None:
    text = _read(".claude/skills/cw-followup/SKILL.md")
    start = text.index("#### `shipped`")
    handler = " ".join(text[start : text.index("\n####", start + 4)].split())
    assert "do not arm or merge it from this handler" in handler
    assert "`next_actions`" in handler
    assert "arm-automerge" not in handler
    assert "arm only" not in handler.lower()


# --- setup.md -----------------------------------------------------------------------


def _step(number: int) -> str:
    text = _read(_SETUP)
    start = text.index(f"### Step {number}:")
    return " ".join(text[start : text.index("\n##", start + 4)].split())


def test_setup_defaults_to_a_human_merge() -> None:
    text = _read(_SETUP)
    assert "default yes for" not in text
    assert "Generated:" not in text
    assert "auto_merge: true  " not in text
    template = text[text.index("## Config template") :]
    assert "\n  auto_merge: false " in template


def test_setup_asks_who_merges_before_it_registers() -> None:
    assert "Who merges the PRs?" in _step(3)
    assert "Never overwrite an explicit value, including under `--reset`" in _step(3)
    step = _step(4)
    assert "cw init <name> --path . --branch <default> --no-onboarding" in step
    assert "`git symbolic-ref refs/remotes/origin/HEAD`" in step
    assert "do not guess `main` or `master`" in step
    assert "Headless with no determinable branch: do not register." in step
    assert (
        "For a repository with no `origin` remote, use the branch checked out in the "
        "main checkout (`git -C <main checkout> symbolic-ref --short HEAD`) and show "
        "it in the preview."
    ) in step
    assert "an `origin` remote and its default branch is unknown" in step


def test_setup_stops_when_registration_is_refused() -> None:
    step = _step(4)
    assert "refuses registration:** stop." in step
    assert "do not enqueue or dispatch anything" in step
    assert "pr: auto_merge: false" in step


def test_setup_handles_an_unverified_handoff() -> None:
    step = _step(4)
    assert "could not verify the merge handoff" in step
    assert "do not enqueue or dispatch." in step


def test_setup_records_each_edit() -> None:
    assert "--record-before <file>" in _step(5)
    assert "--record-after <file>" in _step(5)


def test_setup_leaves_permission_settings_to_the_owner() -> None:
    step = _step(6)
    assert "Do not edit permission settings yourself" in step
    assert "changing only that line" in step
    assert "never Read, `cat` or otherwise print it" in step
    assert "Do not copy the file anywhere" in step
    assert "set -o pipefail jq -S 'del(.permissions.allow[]?" in step
    assert "<settings> | sha256sum" in step
    assert "echo '{}' | jq -S" in step
    assert "**Both commands succeed and the hashes are equal:**" in step
    assert "a command fails" in step
    assert "skip `--record-after`" in step


def test_setup_treats_an_unset_origin_head_as_information() -> None:
    step = _step(7)
    assert "check-merge-allowed --repo-path <repo> --no-pr" in step
    assert "`git remote set-head origin -a`. That is not a failure." in step


def test_setup_stops_when_the_handoff_check_fails() -> None:
    step = _step(7)
    assert "**If any check in this step fails:**" in step
    assert "report which one and the fix" in step
    assert "update the installed scripts" in step
    assert "Do not enqueue or dispatch until the check passes." in step


def test_setup_blocks_only_on_the_required_facts() -> None:
    step = _step(8)
    required, information = step.split("**Information only.**")
    assert "Who can merge" in required
    assert "autoMergeRequest" in required
    assert "Do not enqueue, dispatch or write `auto_merge: true`" in required
    assert "branch protection and rulesets" in information
    assert "does not block" in information


def test_setup_scopes_the_merge_evidence_to_github_pr_repositories() -> None:
    assert _step(8).startswith(
        "### Step 8: Verify who can merge This step applies to repositories with a "
        "GitHub PR flow; step 9 covers the rest."
    )


def test_setup_without_a_client_does_not_record_edits() -> None:
    assert "declined this machine's `cw` configuration:** skip `cw init`" in _step(4)
    recording = _step(5)
    assert "**With no client registered:**" in recording
    assert "without `--record-before` and `--record-after`" in recording
    assert "Step 10's undo does not cover them" in recording
    assert "file list from the Step 2 preview is what to revert by hand" in recording
    assert "With no client registered, skip both record commands" in _step(6)
    undo = _step(10)
    assert "With no client registered there is no setup record" in undo
    assert "revert the files in the Step 2 preview by hand" in undo


def test_setup_hands_off_a_branch_only_where_origin_exists() -> None:
    with_origin, without_origin = _step(9).split("**No `origin` remote:**")
    assert "**With an `origin` remote" in with_origin
    assert "enqueue with `--hold-finalize`" in with_origin
    assert "`git diff <base>...<branch>`" in with_origin
    assert "cw cannot dispatch to this repository" in without_origin
    assert "do not enqueue" in without_origin
    assert "Setup ends with the repository registered" in without_origin
    assert "owner merges any local branch themselves" in without_origin
    assert "--hold-finalize" not in without_origin


def test_setup_shows_the_undo() -> None:
    assert "cw init <name> --remove --dry-run cw init <name> --remove" in _step(10)
