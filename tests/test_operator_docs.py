"""Pin the README, the recipes and the pages they link to against cw (#4425)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from scripts.inventory_cw_usage import check_report, read_bundle, split_fences

from cw.cli import main
from cw.config import orchestrator_config_file
from tests._shared.git_repos import git_in
from tests._shared.guided_run import CLIENT, TICKET, build_guided_run

if TYPE_CHECKING:
    from collections.abc import Callable

_REPO_ROOT = Path(__file__).resolve().parents[1]
_README = _REPO_ROOT / "README.md"
_RECIPES = _REPO_ROOT / "docs" / "recipes.md"
_REHEARSAL = _REPO_ROOT / "docs" / "rfc-0026-a2-guided-rehearsal-2026-12.md"
_INSTALL = _REPO_ROOT / "docs" / "INSTALL.md"
# Split out of the README (#4583).
_WALKTHROUGH = _REPO_ROOT / "docs" / "work-one-issue.md"
_SPLIT = _REPO_ROOT / "docs" / "how-cw-splits-a-ticket.md"
_MOVED = [_WALKTHROUGH, _SPLIT]
_DOCS_INDEX = _REPO_ROOT / "docs" / "README.md"
_CONTRIBUTING = _REPO_ROOT / "CONTRIBUTING.md"

_README_OUTLINE = [
    "## Choose what you want to do",
    "## Install",
    "## Work one issue",
    "## Documentation",
    "## License",
]
_README_GROUPS = [
    "### Use cw",
    "### Run a queue",
    "### Develop and release cw",
    "### Agent-facing contracts",
    "### Records",
]
# Half of the 175 lines the README had before #4583.
_README_MAX_LINES = 87
_GUIDED = "## One issue (guided)"
_QUEUE = "## Managed queue (agent-issued ticks)"
_CONNECTED = "## Connected dispatcher"
_MIXED = "## Mixed clients and automation"
_PATH_SECTIONS = [
    "### Minimal files",
    "### Effective overrides",
    "### Expected output",
    "### Stop",
    "### Recovery",
    "### Rollback",
]
_SCOPED_SUPERVISOR = (
    "A supervisor scoped with `-c <client>` blocks ticks for another client on the "
    "same state directory; drop `-c` to serve more than one queued client."
)
_DIAGRAM_END = (
    "PR open; auto-merge armed only where the repository permits it "
    "(new setups: off; an existing setup with no `pr.auto_merge` key still allows it)"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _headings(text: str, level: int) -> list[str]:
    prose, _ = split_fences(text)
    return re.findall(rf"^#{{{level}}} .+$", prose, flags=re.MULTILINE)


def _section(text: str, heading: str) -> str:
    """The body of a ``##`` *heading*, up to the next one."""
    _, _, rest = text.partition(f"\n{heading}\n")
    assert rest, f"no section {heading!r}"
    return rest.split("\n## ", 1)[0]


def _fences(text: str, language: str) -> list[str]:
    _, fences = split_fences(text)
    return ["\n".join(f.lines) for f in fences if f.language == language]


def _unqualified_opt_in(text: str) -> list[str]:
    """Sentences that say "opted in" without the existing-setup exception."""
    return [
        sentence
        for sentence in re.split(r"(?<=[.!?])\s+", _flat(text))
        if "opted in" in sentence.lower() and "no `pr.auto_merge` key" not in sentence
    ]


def test_operator_docs_match_the_command_tree() -> None:
    report = check_report(_REPO_ROOT, main, read_bundle(_REPO_ROOT))
    assert {key: found for key, found in report.items() if found} == {}


def test_readme_follows_the_outline() -> None:
    assert _headings(_read(_README), 2) == _README_OUTLINE


def test_readme_is_a_landing_page() -> None:
    text = _read(_README)
    assert len(text.splitlines()) <= _README_MAX_LINES
    for target in (
        "docs/README.md",
        "docs/work-one-issue.md",
        "docs/how-cw-splits-a-ticket.md",
        "CONTRIBUTING.md",
    ):
        assert f"]({target})" in text
    assert "## How cw splits a ticket" not in text
    assert "Stage 0: Intake" not in text
    assert _headings(_section(text, "## Documentation"), 3) == _README_GROUPS


def test_readme_leaves_command_tables_to_the_reference() -> None:
    assert "| Command |" not in _read(_README)


@pytest.mark.parametrize("heading", [_GUIDED, _QUEUE, _CONNECTED])
def test_each_path_has_every_section(heading: str) -> None:
    assert _headings(_section(_read(_RECIPES), heading), 3) == _PATH_SECTIONS


@pytest.mark.parametrize("heading", [_CONNECTED, _MIXED])
def test_scoped_supervisor_is_explained(heading: str) -> None:
    assert _SCOPED_SUPERVISOR in _flat(_section(_read(_RECIPES), heading))


def test_queue_path_leaves_worker_permissions_to_the_user() -> None:
    section = _section(_read(_RECIPES), _QUEUE)
    assert "(INSTALL.md#worker-permissions)" in section
    assert "Granting `Bash(cw:*)` is optional." in _flat(section)
    assert "--onboard-only" not in section


@pytest.mark.parametrize(
    "path", [_README, _WALKTHROUGH, _RECIPES], ids=lambda path: path.name
)
def test_guided_claim_stops_at_pr_creation(path: Path) -> None:
    assert (
        "run live on v1.135.0 up to PR creation, in one session. "
        "The merge and a resumed run have not been shown."
    ) in _flat(_read(path))


def test_operator_exit_and_delivery_are_untested() -> None:
    recipes = _read(_RECIPES)
    assert (
        "| Operator exit and notifications | untested | untested | untested |"
        in _section(recipes, "## Harness differences")
    )
    _, _, table = _section(recipes, _CONNECTED).partition(
        "| Path | Status |\n|---|---|\n"
    )
    statuses = [row.split(" | ")[1] for row in table.split("\n\n", 1)[0].splitlines()]
    assert statuses
    assert all(status.startswith("untested") for status in statuses), statuses


def test_rehearsal_stays_incomplete_until_its_steps_are_recorded() -> None:
    """Plan obligation PF-4e397add-7: A4 must not read A2 as complete."""
    status = _flat(_read(_REHEARSAL).split("**Status: ", 1)[1].split("\n\n", 1)[0])
    assert status.startswith("partly run.**")
    assert (
        "A2 is not complete until those per-step results are recorded, "
        "and A4 must not treat it as complete before then."
    ) in status


def test_opt_in_claim_needs_the_existing_setup_exception() -> None:
    bad = "Auto-merge is armed only where\nthe repository opted in."
    good = (
        "Auto-merge is armed where the repository opted in, or where an existing "
        "setup has no `pr.auto_merge` key."
    )
    assert _unqualified_opt_in(bad) == [_flat(bad)]
    assert _unqualified_opt_in(good) == []
    for path in (_README, _RECIPES, *_MOVED, _DOCS_INDEX, _CONTRIBUTING):
        assert _unqualified_opt_in(_read(path)) == [], path


def test_ticket_split_diagram_shows_the_dispatched_stages_and_the_merge_rule() -> None:
    split = _read(_SPLIT)
    diagram = next(body for body in _fences(split, "text") if "[PLAN]" in body)
    assert "[PLAN] -> [IMPL] -> [REVIEW] -> [FINALIZE]" in diagram
    assert _flat(diagram).endswith(_DIAGRAM_END)
    for path in (_README, *_MOVED):
        assert "HARDEN" not in _read(path), path


def test_guided_status_example_matches_the_command(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = build_guided_run(make_git_repo, tmp_path, monkeypatch)
    actual = run.status()
    actual["local_tip"] = "<sha>"
    documented = json.loads(_fences(_section(_read(_RECIPES), _GUIDED), "json")[0])

    assert list(documented) == list(actual)
    assert documented == actual

    monkeypatch.chdir(run.repo)
    git_in(run.repo, "worktree", "remove", "--force", str(run.worktree))
    result = CliRunner().invoke(main, ["guided", "status", TICKET, "-c", CLIENT])
    assert json.loads(result.stdout)["next"] == "worktree"


def test_documented_commands_print_the_documented_lines(
    make_git_repo: Callable[..., Path],
) -> None:
    repo = make_git_repo("demo")
    recipes = _read(_RECIPES).replace("/path/to/demo", str(repo))
    walkthrough = _read(_WALKTHROUGH).replace("/path/to/demo", str(repo))

    def check(command: str, *lines: str) -> None:
        """*command* is documented, exits 0 and prints each documented line."""
        assert f"cw {command}" in recipes
        result = CliRunner().invoke(main, command.split())
        assert result.exit_code == 0, result.output
        for line in lines:
            assert line in recipes
            assert line in result.output

    init = f"init demo --path {repo} --branch main --no-auto-merge --no-onboarding"
    merge = (
        f"  wrote {repo}/.claude/project-config.yaml: "
        "pr.auto_merge: false (a human merges)"
    )
    check(init, "Added client 'demo' to configuration.", merge)
    assert f"cw {init}" in walkthrough
    assert merge in walkthrough

    check("dev-queue add 123 -c demo", "Enqueued 123 -> demo (priority=0)")
    check(
        "config stops -c demo",
        "before implementation: none (default)",
        "before review: none (default)",
    )

    orchestrator = orchestrator_config_file()
    orchestrator.parent.mkdir(parents=True, exist_ok=True)
    ceiling = _fences(_section(recipes, _QUEUE), "yaml")[0]
    orchestrator.write_text(ceiling, encoding="utf-8")
    check(
        "config concurrency get -c demo",
        "Client demo configured ceiling: 1 (source: declared)",
    )
    check("lane pause demo default")
    check("lane resume demo default")


def _between(text: str, start: str, end: str) -> str:
    return text[text.index(start) : text.index(end)]


def _rollback() -> str:
    return _between(
        _read(_INSTALL), "### Roll back to an older version", "## Post-Install Setup"
    )


def _run_move_aside(tmp_path: Path) -> subprocess.CompletedProcess[bytes]:
    """Run the documented move-aside block with *tmp_path* as HOME and cwd."""
    (block,) = [b for b in _fences(_rollback(), "bash") if ".cw-skills-manifest" in b]
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    return subprocess.run(["bash", "-c", block], env=env, cwd=tmp_path, check=False)


def test_upgrading_links_the_session_state_procedure() -> None:
    section = _between(
        _read(_INSTALL), "### Upgrading", "### Roll back to an older version"
    )
    assert "(dispatch-runbook.md#upgrading-session-state-from-before-v22)" in section
    assert "older than v1.132.0" in _flat(section)


def test_rollback_names_the_skills_install_floor() -> None:
    section = _flat(_rollback())
    assert "v1.122.0 or later" in section
    assert "scripts/install-skills.sh" in section


def test_rollback_move_aside_takes_only_what_cw_owns(tmp_path: Path) -> None:
    home = tmp_path / ".claude"
    (home / "commands").mkdir(parents=True)
    (home / "skills" / "owned").mkdir(parents=True)
    (home / "commands" / "owned.md").write_text("new")
    (home / "commands" / "mine.md").write_text("mine")
    (home / "commands" / "linked.md").symlink_to(tmp_path / "gone")
    (home / ".cw-skills-manifest").write_text(
        "commands/owned.md\ncommands/linked.md\nskills/owned\ncommands/absent.md\n"
    )
    (home / ".cw-skills-receipt.json").write_text("{}")

    assert _run_move_aside(tmp_path).returncode == 0

    (saved,) = home.glob(".cw-rollback-*")
    assert (saved / "commands" / "owned.md").read_text() == "new"
    assert (saved / "commands" / "linked.md").is_symlink()
    assert (saved / "skills" / "owned").is_dir()
    assert (saved / ".cw-skills-manifest").is_file()
    assert (saved / ".cw-skills-receipt.json").is_file()
    assert not (home / "commands" / "owned.md").exists()
    assert (home / "commands" / "mine.md").read_text() == "mine"


def test_rollback_move_aside_accepts_no_manifest_or_receipt(tmp_path: Path) -> None:
    home = tmp_path / ".claude"
    home.mkdir()
    (home / "mine.md").write_text("mine")

    assert _run_move_aside(tmp_path).returncode == 0

    (saved,) = home.glob(".cw-rollback-*")
    assert list(saved.iterdir()) == []
    assert (home / "mine.md").read_text() == "mine"


def test_rollback_move_aside_stops_without_a_claude_dir(tmp_path: Path) -> None:
    """A failed ``cd`` must not let the block run against the current directory."""
    receipt = tmp_path / ".cw-skills-receipt.json"
    receipt.write_text("{}")

    assert _run_move_aside(tmp_path).returncode != 0

    assert receipt.is_file()
