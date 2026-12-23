"""Stop and resume of ``/guided-issue``: a second run repeats no remote write.

The skill's own ``cw guided`` fences are extracted, run in bash with a recording
``cw`` shim, and the recorded argv is replayed into the real CLI in process. That
ties the documented commands to the real behaviour.

Not proven here: that a model runs these fences, stops at a stop or waits for an
answer, and that GitHub behaves like the fake. ``gh pr create`` belongs to the
project ship-it; only the decision that leads to it is exercised.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest
from click.testing import CliRunner

from cw.cli import main
from tests._shared.git_repos import _clean_git_env, git_in
from tests._shared.guard_fences import substitute_fence_placeholders
from tests._shared.guided_run import (
    BRANCH,
    CLIENT,
    TICKET,
    TRAILER,
    GuidedRun,
    build_guided_run,
)
from tests._shared.workflow_text import _bash_fences, _skill
from tests._tool_fakes import RecordingShim

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

PLAN = "Plan"
IMPLEMENT = "Implement"
REVIEW = "Review"
FINALIZE = "Finalize"


class Effects(NamedTuple):
    """Everything a duplicate would change."""

    comments: int
    origin_tip: str
    prs: int


def _section(heading: str) -> str:
    """The body of the skill's ``## <n>. <heading>`` section."""
    doc = _skill("guided-issue/SKILL.md")
    for part in doc.split("\n## ")[1:]:
        title, _, body = part.partition("\n")
        if title.split(". ", 1)[-1] == heading:
            return body
    msg = f"no section {heading!r} in the guided-issue skill"
    raise AssertionError(msg)


class SkillRunner:
    """Runs the ``cw guided`` fences of the skill against a :class:`GuidedRun`."""

    def __init__(self, run: GuidedRun, tmp_path: Path) -> None:
        self.run = run
        self.shim = RecordingShim(tmp_path, "cw")
        self.pr_url = "https://github.com/acme/repo/pull/7"
        self.planned = 0

    def _argv(self, fence: str) -> list[str]:
        """The argv bash passes to ``cw`` for *fence*, placeholders filled in."""
        script = substitute_fence_placeholders(
            fence,
            {
                "ticket-id": TICKET,
                "client": CLIENT,
                "pr-url": self.pr_url,
                "pr|local": "pr",
            },
        )
        assert "<" not in script, script
        before = len(self.shim.calls)
        subprocess.run(
            ["/bin/bash", "-c", script],
            cwd=self.run.worktree,
            env=self.shim.env(_clean_git_env()),
            check=True,
        )
        calls = self.shim.calls[before:]
        assert len(calls) == 1, fence
        return calls[0]

    def fence(self, heading: str, needle: str) -> dict[str, Any]:
        """Run the one kind of fence in *heading* that contains *needle*."""
        fences = {f for f in _bash_fences(_section(heading)) if needle in f}
        assert len(fences) == 1, (heading, needle, fences)
        result = CliRunner().invoke(main, self._argv(fences.pop()))
        assert result.exit_code == 0, result.output
        payload: dict[str, Any] = json.loads(result.stdout)
        return payload

    def start(self) -> dict[str, Any]:
        """The status fence every run and resume begins with."""
        return self.fence("Start here, every time", "cw guided status")

    def intake(self) -> None:
        self.fence("Intake", "--phase intake")

    def plan(self, *, record: bool = True) -> dict[str, Any]:
        """The phase as documented; a planning run never writes the same text twice."""
        start = " ".join(_section("Start here, every time").split())
        reuse = "do not rerun planning" in start
        if not (reuse and "plan.md" in self.start()["cw_files"]):
            self.planned += 1
            self.run.write_cw("plan.md", f"# Plan\n\nplanning run {self.planned}\n")
        comment = self.fence(PLAN, "cw guided comment")
        if record:
            self.fence(PLAN, "--phase plan")
        return comment

    def implement(self, *, record: bool = True) -> dict[str, Any]:
        """The phase as documented: no agent when the trailer is already there."""
        status = self.start()
        if not status["impl_trailer"]:
            self.run.commit(f"feat: x\n\n{TRAILER}")
            status = self.start()
        pushed: dict[str, Any] = {"pushed": False}
        if status["unpushed"]:
            pushed = self.fence(IMPLEMENT, "cw guided push")
        if record:
            self.fence(IMPLEMENT, "--phase implement")
        return pushed

    def review(self) -> None:
        if self.start()["unpushed"]:
            self.fence(REVIEW, "cw guided push")
        self.fence(REVIEW, "--phase review")

    def finalize(self, *, link: bool = True) -> None:
        """Push, create a PR only when status shows none, then link it."""
        self.fence(FINALIZE, "cw guided push")
        if self.fence(FINALIZE, "cw guided status")["pr"] is None:
            self.pr_url = self.run.gh.add_pr(7, BRANCH, self.run.head())
        if link:
            self.run.write_cw("pr-link.md", f"PR: {self.pr_url}\n")
            self.fence(FINALIZE, "--kind pr-link")

    def effects(self) -> Effects:
        run = self.run
        return Effects(len(run.gh.thread), run.origin_tip(), len(run.gh.prs))


@pytest.fixture
def skill(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SkillRunner:
    return SkillRunner(build_guided_run(make_git_repo, tmp_path, monkeypatch), tmp_path)


def _run_switch_fence(run: GuidedRun) -> subprocess.CompletedProcess[bytes]:
    """The skill's one ``git switch`` fence, run in the session's worktree."""
    fences = [f for f in _bash_fences(_section("Intake")) if f.startswith("git switch")]
    assert len(fences) == 1
    script = substitute_fence_placeholders(
        fences[0], {"branch-name": BRANCH, "base": "main"}
    )
    return subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=run.worktree,
        env=_clean_git_env(),
        check=False,
    )


def test_a_full_run_has_one_of_each_effect(skill: SkillRunner) -> None:
    assert skill.start()["next"] == "intake"
    skill.intake()
    assert skill.start()["next"] == "plan"
    skill.plan()
    assert skill.start()["next"] == "implement"
    skill.implement()
    assert skill.start()["next"] == "review"
    skill.review()
    assert skill.start()["next"] == "finalize"
    skill.finalize()
    assert skill.start()["next"] == "finalize_open_pr"
    assert skill.effects() == Effects(2, skill.run.head(), 1)


def test_a_harness_worktree_is_switched_in_place(
    skill: SkillRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill.run.throwaway_worktree(monkeypatch)
    assert skill.start()["next"] == "worktree"
    assert skill.fence("Intake", "cw guided switch-check")["allowed"] is True

    assert _run_switch_fence(skill.run).returncode == 0

    assert skill.start()["next"] == "intake"


def test_the_switch_keeps_an_ignored_file_the_target_tracks(
    skill: SkillRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The content of an ignored file is not in git, so no switch may replace it."""
    run = skill.run
    run.throwaway_worktree(monkeypatch)
    (run.repo / ".env").write_text("tracked\n", encoding="utf-8")
    git_in(run.repo, "add", ".env")
    git_in(run.repo, "commit", "-m", "track .env")
    git_in(run.repo, "push", "origin", "main")
    (run.repo / ".git" / "info" / "exclude").write_text(".env\n", encoding="utf-8")
    local = run.worktree / ".env"
    local.write_text("local secret\n", encoding="utf-8")
    assert skill.fence("Intake", "cw guided switch-check")["allowed"] is True

    assert _run_switch_fence(run).returncode != 0

    assert local.read_text(encoding="utf-8") == "local secret\n"


def test_stop_after_the_plan_comment(skill: SkillRunner) -> None:
    skill.intake()
    assert skill.plan(record=False)["posted"] is True
    before = skill.effects()

    assert skill.start()["next"] == "plan"
    assert skill.plan()["present"] is True

    assert skill.effects() == before
    assert skill.start()["next"] == "implement"


def test_stop_between_the_commit_and_the_push(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    head = skill.run.commit(f"feat: x\n\n{TRAILER}")

    assert skill.start()["next"] == "implement"
    assert skill.implement()["pushed"] is True

    assert skill.run.head() == head
    assert skill.run.origin_tip() == head


def test_stop_after_the_implement_push(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    skill.implement(record=False)
    before = skill.effects()
    head = skill.run.head()

    status = skill.start()
    assert (status["next"], status["impl_trailer"], status["unpushed"]) == (
        "implement",
        True,
        0,
    )
    assert skill.implement()["pushed"] is False
    assert skill.fence(IMPLEMENT, "cw guided push")["skipped"] is True

    assert skill.run.head() == head
    assert skill.effects() == before
    assert skill.start()["next"] == "review"


def test_stop_after_review(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    skill.implement()
    skill.review()
    skill.run.write_cw("review-comment.md", "voided: finding 1\n")
    assert skill.fence(REVIEW, "cw guided comment")["posted"] is True
    before = skill.effects()

    assert skill.start()["next"] == "finalize"
    skill.review()
    assert skill.fence(REVIEW, "cw guided comment")["present"] is True
    assert skill.effects() == before


def test_stop_around_a_review_fix_push(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    skill.implement()
    fix = skill.run.commit("fix: finding")

    status = skill.start()
    assert (status["next"], status["unpushed"]) == ("review", 1)
    assert skill.fence(REVIEW, "cw guided push")["pushed"] is True
    before = skill.effects()

    assert skill.start()["next"] == "review"
    assert skill.fence(REVIEW, "cw guided push")["skipped"] is True
    skill.review()
    assert skill.effects() == before
    assert before.origin_tip == fix


def test_review_comment_is_posted_once(skill: SkillRunner) -> None:
    skill.run.write_cw("review-comment.md", "voided: finding 1\n")
    assert skill.fence(REVIEW, "cw guided comment")["posted"] is True
    assert skill.fence(REVIEW, "cw guided comment")["present"] is True
    assert skill.effects().comments == 1


def test_stop_after_a_finalize_push_and_before_the_pr(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    skill.implement()
    skill.review()
    skill.run.commit("docs: changelog")
    skill.fence(FINALIZE, "cw guided push")
    before = skill.effects()

    status = skill.start()
    assert (status["next"], status["unreviewed_commits"]) == ("review", 1)
    skill.review()
    assert skill.effects() == before
    assert skill.start()["next"] == "finalize"
    skill.finalize()
    assert skill.effects() == Effects(before.comments + 1, before.origin_tip, 1)


def test_stop_after_pr_creation_and_before_the_link(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    skill.implement()
    skill.review()
    skill.finalize(link=False)
    before = skill.effects()

    assert skill.start()["next"] == "finalize_open_pr"
    skill.finalize()
    after = skill.effects()
    assert after == before._replace(comments=before.comments + 1)


def test_stop_after_the_link(skill: SkillRunner) -> None:
    skill.intake()
    skill.plan()
    skill.implement()
    skill.review()
    skill.finalize()
    before = skill.effects()

    assert skill.start()["next"] == "finalize_open_pr"
    skill.finalize()
    assert skill.effects() == before


def test_a_debt_issue_is_filed_with_its_title_unexpanded(tmp_path: Path) -> None:
    """One run of the documented fence is one ``gh issue create``."""
    fences = [f for f in _bash_fences(_section(FINALIZE)) if "gh issue create" in f]
    assert len(fences) == 1
    title = 'retry `helper` ignores "$HOME"'
    shim = RecordingShim(tmp_path, "gh")
    subprocess.run(
        ["/bin/bash", "-c", fences[0].replace("<issue-title>", title)],
        cwd=tmp_path,
        env=shim.env(_clean_git_env()),
        check=True,
    )
    assert shim.calls == [
        [
            "issue",
            "create",
            "--title",
            title,
            "--body-file",
            ".cw/debt-issue.md",
            "--label",
            "review-debt",
        ]
    ]
