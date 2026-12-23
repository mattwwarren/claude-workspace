"""Text pins for the ``/guided-issue`` skill and the phase docs it relies on.

These pin the instructions: phase order, a stop before each side effect, one
answer per stop and the overrides. They do not show that a model obeys them.
The detection fences of the phase docs are run in bash against a sandbox.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from click.testing import CliRunner

from cw.cli import main
from tests._cli_review_helpers import (
    _accepted_payload,
    _defer_entry,
    _seed_review_row,
    _session_repo,
    _verdict_payload,
)
from tests._review_debt_helpers import _register_debt_client, _stub_visibility
from tests._shared.git_repos import _clean_git_env, git_in
from tests._shared.guard_fences import substitute_fence_placeholders
from tests._shared.workflow_text import _bash_fences, _cmd, _skill
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from collections.abc import Callable

_STOP = re.compile(r"^\*\*STOP `([a-z-]+)`\.\*\*", re.MULTILINE)
_FENCE = re.compile(r"^```bash\n(.*?)^```$", re.MULTILINE | re.DOTALL)
_HEADING = re.compile(r"^#+ ", re.MULTILINE)

# Every command the skill's fences may contain, by whether it needs a stop.
_SIDE_EFFECTS = (
    "git fetch origin",
    "git switch ",
    "git worktree add ",
    "printf ",
    "cw init ",
    "cw worktree setup ",
    "cw ticket snapshot ",
    "cw guided push ",
    "cw guided comment ",
    "<finalize-script> no-arm set ",
    "gh label create ",
    "gh issue create ",
)
_NO_STOP = (
    "cw guided status ",
    "cw guided switch-check ",
    "cw guided record ",
    "cw guided offer ",
    "cw guided preview ",
    "cw guided --help",
    "cw review decided ",
    "cw review converge config",
    "cw review adjudicate --help",
    "cw post-comment ",
    "git check-ignore ",
    "git rev-parse HEAD",
    "git diff ",
    "gh repo view ",
    "gh pr view ",
    "gh issue list ",
    "gh issue view ",
    "gh label list ",
    "grep -L ",
    "<finalize-script> check-automerge-allowed ",
    "<finalize-script> no-arm status ",
)

# Every side-effect fence in document order, with the stop that releases it.
_FENCE_STOPS = [
    ("git fetch origin", "intake-start"),
    ("git switch", "worktree"),
    ("git worktree add", "worktree"),
    ("printf", "exclude"),
    ("cw init", "client"),
    ("cw worktree setup", "worktree-setup"),
    ("cw ticket snapshot", "snapshot"),
    ("<finalize-script> no-arm set", "no-arm"),
    ("cw guided comment", "plan-comment"),
    ("cw guided push", "implement-push"),
    ("cw guided push", "review-push"),
    ("cw guided comment", "review-comment"),
    ("<finalize-script> no-arm set", "finalize-no-arm"),
    ("gh label create", "debt-label"),
    ("gh issue create", "debt-file"),
    ("cw guided push", "finalize-push"),
    ("cw guided comment", "pr-link"),
    ("cw guided push", "ci-push"),
]

# Stop names in document order, by phase.
_STOPS = {
    "1. Intake": [
        "intake-start",
        "worktree",
        "exclude",
        "client",
        "worktree-setup",
        "snapshot",
        "no-arm",
    ],
    "2. Plan": ["plan-start", "plan-comment"],
    "3. Implement": ["implement-start", "implement-push"],
    "4. Review": ["review-start", "review-fix", "review-push", "review-comment"],
    "5. Finalize": [
        "finalize-start",
        "finalize-no-arm",
        "review-debt",
        "debt-label",
        "debt-file",
        "finalize-push",
        "pr-create",
        "pr-body",
        "monitor",
        "pr-link",
        "ci-push",
    ],
    "Offer automation": ["automate-apply"],
}


_ADJUDICATE = (
    "cw review adjudicate --no-debt-filing --deferred-findings-out"
    " .cw/deferred-findings.md -"
)


def _doc() -> str:
    return _skill("guided-issue/SKILL.md")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _sections() -> dict[str, str]:
    parts = _doc().split("\n## ")[1:]
    return {part.partition("\n")[0]: part.partition("\n")[2] for part in parts}


def _needs_stop(command: str) -> bool:
    """Whether one fence line has a side effect; an unlisted command fails."""
    if "--comments-json" in command:
        return False
    if command.startswith(_SIDE_EFFECTS):
        return True
    assert command.startswith(_NO_STOP), f"classify this command: {command}"
    return False


class TestShape:
    def test_frontmatter(self) -> None:
        _, frontmatter, _ = _doc().split("---", 2)
        meta = yaml.safe_load(frontmatter)
        assert meta["name"] == "guided-issue"
        assert meta["argument-hint"] == "<ticket-id>"
        assert "stopping for your go before each side effect" in meta["description"]

    def test_phase_order_and_docs(self) -> None:
        numbered = [title for title in _sections() if title[0].isdigit()]
        assert numbered == [title for title in _STOPS if title[0].isdigit()]
        for title, name in zip(
            numbered, ("intake", "plan", "impl", "review", "finalize"), strict=True
        ):
            assert (
                _sections()[title]
                .lstrip()
                .startswith(f"Doc: `.claude/commands/auto-dev-{name}.md`")
            )

    def test_stops_are_unique_and_in_order(self) -> None:
        for title, names in _STOPS.items():
            assert _STOP.findall(_sections()[title]) == names
        found = _STOP.findall(_doc())
        assert len(found) == len(set(found)) == sum(map(len, _STOPS.values()))

    def test_every_side_effect_fence_has_its_own_stop_just_before_it(self) -> None:
        doc = _doc()
        used: list[tuple[str, str]] = []
        previous_end = 0
        for match in _FENCE.finditer(doc):
            lead = doc[previous_end : match.start()]
            previous_end = match.end()
            headings = list(_HEADING.finditer(lead))
            if headings:
                lead = lead[headings[-1].start() :]
            commands = match.group(1).strip().splitlines()
            if any(_needs_stop(line) for line in commands):
                assert len(commands) == 1, commands
                stops = _STOP.findall(lead)
                prefix = next(p for p in _SIDE_EFFECTS if commands[0].startswith(p))
                # The one shared stop: the person gets a switch or a new worktree.
                if not stops and prefix == "git worktree add ":
                    assert used[-1:] == [("git switch", "worktree")], commands
                    stops = ["worktree"]
                assert stops, commands
                used.append((prefix.strip(), stops[-1]))
        # Explicit, so a fence cannot borrow a stop that has no fence of its own.
        assert used == _FENCE_STOPS

    def test_every_phase_records_after_its_last_required_stop(self) -> None:
        for title, phase in (
            ("1. Intake", "intake"),
            ("2. Plan", "plan"),
            ("3. Implement", "implement"),
            ("4. Review", "review"),
            ("5. Finalize", "finalize"),
        ):
            body = _sections()[title]
            last_stop = list(_STOP.finditer(body))[-1].start()
            assert body.index(f"--phase {phase}") > last_stop

    @pytest.mark.parametrize(
        "banned",
        ["cw dev-queue", "serve", "gh pr merge", "arm-automerge", "no-arm release"],
    )
    def test_no_fence_dispatches_or_merges(self, banned: str) -> None:
        assert not [f for f in _bash_fences(_doc()) if banned in f]


class TestWhereItRuns:
    """A clean harness worktree is switched in place, with no relaunch (#4534)."""

    def _where(self) -> str:
        intake = _sections()["1. Intake"]
        return intake.split("### Where it runs\n")[1].split("\n### ")[0]

    def test_the_switch_preview_names_both_branches(self) -> None:
        assert (
            "for a switch: the directory, the old branch or detached commit, the new"
            " branch, and that the old branch is kept" in _flat(self._where())
        )

    def test_the_check_is_rerun_after_the_go_and_before_the_switch(self) -> None:
        where = self._where()
        stop = where.index("**STOP `worktree`.**")
        switch = where.index("\ngit switch --no-track --no-overwrite-ignore -c")
        between = _flat(where[stop:switch])
        assert "After the go, rerun the command above." in between
        assert (
            "Switch only when `allowed` is still true and `current`, `branch_exists`"
            " and `holder` are unchanged. Otherwise show the new result and stop"
            " again." in between
        )

    def test_a_switch_keeps_this_session(self) -> None:
        where = _flat(self._where())
        assert "continue in this session. Do not ask for a new one." in where
        assert (
            "When `branch_exists` is true, run `git switch --no-overwrite-ignore"
            " <branch-name>` instead." in where
        )
        assert (
            "If git refuses because a file would be overwritten, show the message"
            " and stop: do not move or delete the file." in where
        )

    def test_the_fallback_gives_every_reason_and_says_why(self) -> None:
        where = _flat(self._where().replace("> ", ""))
        assert (
            "This directory cannot be switched to `<branch-name>`: <every entry of"
            " `reasons`>. A new worktree is needed, and this session cannot move into"
            " it." in where
        )

    def test_a_held_branch_is_neither_created_nor_switched(self) -> None:
        where = _flat(self._where())
        assert "When `holder` is set, neither create nor switch." in where
        assert (
            "If the reason says the main checkout holds the branch, ask the person to"
            " switch the main checkout to another branch first" in where
        )
        assert "Otherwise ask the person to open a session at `holder`" in where

    def test_a_failed_check_runs_neither_command(self) -> None:
        assert (
            "If it exits non-zero for any other reason, show the message and stop:"
            " run neither `git switch` nor `git worktree add`." in _flat(self._where())
        )

    def test_a_new_worktree_is_not_joined_to_a_cd(self) -> None:
        fences = [f for f in _bash_fences(_doc()) if "git worktree add" in f]
        assert fences
        assert not [f for f in fences if "cd " in f or "&&" in f]
        assert "Never join it to a `cd` into the new worktree" in _flat(self._where())

    def test_the_person_is_warned_the_worktree_may_be_removed(self) -> None:
        where = _flat(self._where().replace("> ", ""))
        assert "Claude Code may remove a worktree it created when you exit" in where
        assert "a resumed run starts again at Intake" in where


class TestExcludeFence:
    def test_a_last_pattern_with_no_newline_survives(self, tmp_path: Path) -> None:
        (fence,) = [f for f in _bash_fences(_doc()) if "info/exclude" in f]
        exclude = tmp_path / "info" / "exclude"
        exclude.parent.mkdir()
        exclude.write_text("secrets.env")
        command = substitute_fence_placeholders(
            fence, {"git-common-dir": str(tmp_path)}
        )

        subprocess.run(["/bin/bash", "-c", command], check=True)

        assert exclude.read_text().splitlines() == ["secrets.env", ".cw/"]


class TestRules:
    def test_one_answer_releases_one_stop(self) -> None:
        rules = _flat(_sections()["Rules"])
        assert "**One answer releases exactly one stop.**" in rules
        assert "Anything other than a clear go means stop." in rules
        assert "**A stop precedes every side effect.**" in rules
        assert "**Each remote write has its own stop:**" in rules

    def test_agents_never_write_remotely(self) -> None:
        assert (
            '"Commit if the phase needs it. Never push, never post a comment, and'
            ' never create or edit a PR."' in _flat(_sections()["Rules"])
        )

    def test_no_settings_no_automation_no_queue(self) -> None:
        rules = _flat(_sections()["Rules"])
        assert "Never write a merge, gate or lane setting" in rules
        assert "**Automation is offered once, and only the person saves it.**" in rules
        assert "Never edit `clients.yaml` to make the change another way." in rules
        assert "Never add this ticket to the dev queue" in rules

    def test_client_preview_names_both_writes(self) -> None:
        intake = _flat(_sections()["1. Intake"])
        preview = intake[intake.index("**STOP `client`.**") : intake.index("cw init")]
        assert "one entry in this machine's `clients.yaml`" in preview
        assert "`.claude/project-config.yaml` with `pr.auto_merge: false`" in preview
        assert "when the repository has no merge setting yet" in preview
        assert "An existing setting is not overwritten." in preview
        rules = _flat(_sections()["Rules"])
        assert "except the one the `client` stop names" in rules

    def test_every_next_value_has_a_destination(self) -> None:
        from cw.cli.guided import NEXT_VALUES

        start = _sections()["Start here, every time"]
        assert not [value for value in NEXT_VALUES if f"`{value}`" not in start]
        flat = _flat(start)
        assert "When `impl_trailer` is true the implementation agent" in flat
        assert "Never spawn it again." in flat


class TestOfferAutomation:
    """One offer after a complete run, saved only by the person (#4424)."""

    def _offer(self) -> str:
        return _flat(_sections()["Offer automation"])

    def _finalize(self) -> str:
        return _flat(_sections()["5. Finalize"])

    def test_session_never_runs_apply_or_undo(self) -> None:
        commands = ("cw guided apply", "cw guided undo")
        assert not [f for f in _bash_fences(_doc()) for c in commands if c in f]
        doc = _flat(_doc())
        for allowed in (
            "Never run `cw guided apply` or `cw guided undo`, whatever words the"
            " person uses for their go.",
            "Say that `cw guided apply` is a command the person runs",
            "To go back later, the person runs"
            " `cw guided undo <ticket-id> -c <client>` themselves.",
        ):
            assert doc.count(allowed) == 1, allowed
            doc = doc.replace(allowed, "")
        assert not [command for command in commands if command in doc]

    def test_the_question_selects_nothing(self) -> None:
        offer = self._offer()
        assert "Nothing is selected." in offer
        assert "Silence, a dismissal or an unclear answer changes nothing" in offer
        assert "Never after a partial, failed or abandoned run." in offer
        assert "`already_offered`: say nothing about automation, and end." in offer
        assert "When `merge_policy.warning` is not null, show it word for word." in (
            offer
        )

    def test_automate_wording_excepts_plan(self) -> None:
        assert (
            "every stage you leave out gets a stop, except `plan`, which has no queue"
            " stop to add" in self._offer().replace("> ", "")
        )
        shown = CliRunner().invoke(main, ["guided", "preview", "--help"]).output
        assert (
            "Every stage not named gets one, except plan, which has no queue stop."
            in _flat(shown)
        )

    def test_the_apply_stop_hands_the_command_over(self) -> None:
        offer = self._offer()
        stop = offer[offer.index("**STOP `automate-apply`.**") :]
        assert "Only when `preview` reports `preview`." in stop
        assert "every `still_stops` entry and every note" in stop
        assert "print `apply_command` exactly as `preview` gave it" in stop
        assert "run it in their own terminal, and end the run. Do not run it." in stop

    def test_a_merged_pr_gets_no_offer(self) -> None:
        assert (
            "If the person has already merged the PR, say so, end the run and offer"
            " nothing: a run is recorded as complete only while its PR is open."
            in self._finalize()
        )
        assert (
            "When it is merged and `recorded.finalize` is null, also say that the run"
            " was not recorded as complete"
            in _flat(_sections()["Start here, every time"])
        )

    def test_no_ci_is_explained(self) -> None:
        finalize = self._finalize()
        assert "a repository without CI gets no automation offer after a PR run" in (
            finalize
        )
        assert "A local result is not affected." in finalize

    def test_pending_checks_keep_the_offer(self) -> None:
        again = "run `cw guided offer <ticket-id> -c <client>` again"
        for text in (self._finalize(), self._offer()):
            assert "offer is not used up" in text
            assert again in text

    def test_both_results_lead_to_the_offer(self) -> None:
        link = "go to [Offer automation](#offer-automation)"
        assert link in self._finalize()
        assert link in _flat(_sections()["Local result"])


class TestOverrides:
    def test_plan_resume_reuses_the_plan_file(self) -> None:
        start = _flat(_sections()["Start here, every time"])
        assert (
            "When `cw_files` already contains `plan.md`, do not rerun planning: go to"
            " the `plan-comment` stop with the file unchanged, then record." in start
        )

    def test_plan_and_review_need_no_row(self) -> None:
        plan = _flat(_sections()["2. Plan"])
        assert "Skip `record-plan-decisions`." in plan
        review = _flat(_sections()["4. Review"])
        assert "--no-row-plan .cw/plan.md" in review
        assert "no handoff is recorded" in review

    def test_review_files_nothing_whatever_context_is_left_over(self) -> None:
        review = _flat(_sections()["4. Review"])
        assert f"`{_ADJUDICATE}`" in review
        assert "Skip the review-debt filing step" in review
        assert "Never run `cw review converge record-round`" in review
        assert "`cw review adjudicate --help` must list `--no-debt-filing`" in _flat(
            _sections()["1. Intake"]
        )
        rules = _flat(_sections()["Rules"])
        assert "belongs to an earlier run" in rules

    def test_review_fix_agent_gets_no_push_instruction(self) -> None:
        review = _flat(_sections()["4. Review"])
        assert "drop every push instruction of Step 3b" in review
        assert "It commits only, and the push happens at the `review-push` stop." in (
            review
        )

    def test_implement_agent_does_not_push(self) -> None:
        assert "The agent does not push." in _sections()["3. Implement"]

    def test_finalize_runs_in_this_session(self) -> None:
        finalize = _flat(_sections()["5. Finalize"])
        assert "Do not spawn the Step 4c agent." in finalize
        assert "With no `## Review adjudication` section, append it." in finalize
        assert "has entries the body lacks, replace that section" in finalize
        assert "never add a second one" in finalize
        assert "Keep every entry and `ticket:` line the body already has." in finalize
        assert "When nothing is missing, write nothing." in finalize
        assert "Skip the append" not in finalize

    def test_finalize_posts_no_second_pr_link(self) -> None:
        finalize = _flat(_sections()["5. Finalize"])
        assert "Do not run item 4 of Step 4d" in finalize
        assert "including on a resume with an open PR" in finalize
        assert "The `pr-link` stop below replaces it" in finalize

    def test_no_arm_is_checked_before_any_push_or_pr(self) -> None:
        finalize = _sections()["5. Finalize"]
        check = finalize.index("no-arm status")
        assert check < finalize.index("no-arm set")
        assert finalize.index("no-arm set") < finalize.index("cw guided push")
        assert "Do not run it." in finalize

    def test_result_check_requires_an_unarmed_open_pr(self) -> None:
        finalize = _flat(_sections()["5. Finalize"])
        assert "the state is `OPEN`, the base is `<base>`" in finalize
        assert "`autoMergeRequest` is null" in finalize

    def test_open_pr_is_reused(self) -> None:
        resume = _flat(_sections()["Resume with an open PR"])
        assert "never create a second PR" in resume
        assert "skip Step 4c, then run Step 4c.6, Step 4d and Stage 5" in resume
        assert "`unreviewed_commits`" in resume

    def test_open_pr_is_not_pushed_to_while_armed(self) -> None:
        resume = _flat(_sections()["Resume with an open PR"])
        check = resume.index("`gh pr view <branch-name> --json autoMergeRequest`")
        assert check < resume.index("Start at the marker check")
        assert "Before any push" in resume
        assert "If it is not null, stop" in resume
        assert "turn auto-merge off themselves on the PR page" in resume
        assert "Push nothing until it is null." in resume

    def test_every_push_with_a_pr_checks_for_arming(self) -> None:
        sections = _sections()
        rules = _flat(sections["Rules"])
        assert "Before every push while a PR exists" in rules
        assert "`gh pr view <branch-name> --json autoMergeRequest`" in rules
        assert "after the go" in rules
        assert "turn auto-merge off themselves on the PR page" in rules
        assert "Push nothing until it is null." in rules
        finalize = _flat(sections["5. Finalize"])
        ci_push = finalize[finalize.index("**STOP `ci-push`.**") :]
        check = ci_push.index("`gh pr view <branch-name> --json autoMergeRequest`")
        assert check < ci_push.index("cw guided push")

    def test_another_tracker_covers_every_emitted_part(self) -> None:
        steps = _flat(_sections()["Comments on another tracker"])
        assert "Repeat steps 3 and 4 for every `part-<n>.md` file" in steps

    def test_local_result_creates_no_pr(self) -> None:
        local = _flat(_sections()["Local result"])
        assert "Do not create a PR." in local
        assert "The person runs the merge." in local

    def test_preflight_covers_old_scripts_and_direct_arming(self) -> None:
        intake = _flat(_sections()["1. Intake"])
        assert 'grep -L "no-arm"' in intake
        assert "arm auto-merge only through `arm-automerge`" in intake
        assert "PR Hygiene Sweep as written" in intake


class TestReviewDebt:
    """Deferrals with no ticket: ask, then one stop per filed issue."""

    def _debt(self) -> str:
        finalize = _sections()["5. Finalize"]
        return finalize.split("### Deferrals with no ticket\n")[1].split("\n### ")[0]

    def test_the_stop_lists_them_and_offers_both_choices(self) -> None:
        debt = _flat(self._debt())
        listed = debt.index("List every deferral that has no `ticket:` line")
        stop = debt.index("**STOP `review-debt`.**")
        assert listed < stop
        ask = debt[stop : debt.index("**STOP `debt-label`.**")]
        assert "file them as issues or to continue without tickets" in ask
        assert "This answer files nothing." in ask

    def test_no_stop_when_every_deferral_has_a_ticket(self) -> None:
        debt = _flat(self._debt())
        assert "If there are none, go on without a stop." in debt
        assert "**STOP `review-debt`.** Only when that list is not empty." in debt

    def test_nothing_is_filed_without_its_own_stop(self) -> None:
        debt = self._debt()
        assert "The skill files nothing by itself." in _flat(debt)
        assert _doc().count("gh issue create") == 1
        stop = debt.index("**STOP `debt-file`.** Before every issue.")
        assert stop < debt.index("gh issue create")
        assert "One go files one issue. Stop again for the next one." in _flat(debt)
        # The other-tracker path has no command fence, so this sentence is its gate.
        gate = "use the tracker's own tool behind the same `debt-file` stop"
        assert gate in _flat(debt)

    def test_filing_follows_the_sweep_and_needs_no_row(self) -> None:
        debt = _flat(self._debt())
        assert "item 4 of Step H3 in `.claude/commands/auto-dev.md`" in debt
        assert "Do not run Steps 2a and 2b of Step 4d" in debt
        assert not [f for f in _bash_fences(_doc()) if "cw review debt" in f]
        # The step the skill points at still files one labelled issue per finding.
        sweep = _cmd("auto-dev.md").split("### Step H3:")[1].split("\n### ")[0]
        item = sweep[sweep.index("\n4. **For each finding") :]
        assert "**File** the ticket" in item
        assert "`review-debt` label" in item

    def test_a_filed_deferral_is_not_filed_again(self) -> None:
        debt = _flat(self._debt())
        assert "add `ticket: <issue-url>` as the last line of that entry" in debt
        assert "If an open issue already covers a deferral, do not file it" in debt

    def test_the_duplicate_search_covers_unlabelled_issues(self) -> None:
        fences = _bash_fences(self._debt())
        searches = [
            line
            for fence in fences
            for line in fence.splitlines()
            if line.startswith("gh issue list ")
        ]
        assert len(searches) == 1
        assert "--search '<search-terms>'" in searches[0]
        assert "--label" not in searches[0]
        assert "For each deferral, search every open issue" in _flat(self._debt())

    def test_the_stop_comes_before_the_pr_creation_phase(self) -> None:
        doc = _doc()
        assert doc.count("**STOP `review-debt`.**") == 1
        filed = doc.index("gh issue create")
        assert doc.index("**STOP `review-debt`.**") < filed
        for creates_pr in (
            "`/prep-pr --skip-review",
            "**STOP `finalize-push`.**",
            "**STOP `pr-create`.**",
        ):
            assert filed < doc.index(creates_pr)

    def test_an_open_pr_resume_reaches_the_stop(self) -> None:
        resume = _flat(_sections()["Resume with an open PR"])
        assert "Start at the marker check in [Finalize](#5-finalize)" in resume
        finalize = _sections()["5. Finalize"]
        assert finalize.index("no-arm status") < finalize.index("STOP `review-debt`")


class TestLeftoverContext:
    """A reused worktree keeps an earlier run's context file and queue row."""

    @pytest.mark.parametrize("skill_command", [True, False])
    def test_only_the_skills_adjudicate_command_files_nothing(
        self,
        skill_command: bool,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        repo = _session_repo(make_git_repo, monkeypatch, client="acme", ticket_id="7")
        _register_debt_client(repo, name="acme", auto_create_issues=True)
        _stub_visibility(monkeypatch, "PRIVATE")
        _seed_review_row("7", "acme")
        gh = FakeGhCli().install(monkeypatch)
        gh.reply("gh", "label", "create")
        gh.reply("gh", "issue", "list", stdout="[]")
        gh.reply("gh", "issue", "create", stdout="https://github.com/o/r/issues/9\n")
        args = shlex.split(_ADJUDICATE)[1:]
        if not skill_command:
            args.remove("--no-debt-filing")
        payload = {
            "verdict": _verdict_payload(
                _accepted_payload(line_start=2, line_end=2, file="src/thing.py")
            ),
            "adjudications": [_defer_entry(file="src/thing.py")],
        }

        result = CliRunner().invoke(main, args, input=json.dumps(payload))

        assert result.exit_code == 0, result.output
        creates = [a for a in gh.argvs() if a[:3] == ["gh", "issue", "create"]]
        # Without the flag the same leftover state files, so the test can fail.
        assert len(creates) == (0 if skill_command else 1)
        assert (repo / ".cw" / "deferred-findings.md").is_file()


def _detection_fence(name: str) -> str:
    fences = [f for f in _bash_fences(_cmd(name)) if "IN_DISPATCH_WORKTREE=false" in f]
    assert len(fences) == 1
    return fences[0]


@pytest.mark.parametrize("name", ["auto-dev-impl.md", "auto-dev-finalize.md"])
class TestDispatchDetection:
    """The checkout on the ticket's branch is used as is, with no second worktree."""

    def _detect(self, name: str, cwd: Path) -> str:
        fence = substitute_fence_placeholders(
            _detection_fence(name), {"branch-name": "dev/1"}
        )
        result = subprocess.run(
            ["/bin/bash", "-c", f'{fence}\nprintf %s "$IN_DISPATCH_WORKTREE"'],
            cwd=cwd,
            env=_clean_git_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout

    def test_cases(
        self, name: str, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        repo = make_git_repo("repo")
        assert self._detect(name, repo) == "false"
        linked = tmp_path / "linked"
        git_in(repo, "worktree", "add", "-b", "dev/1", str(linked))
        assert self._detect(name, linked) == "true"
        assert self._detect(name, repo) == "false"
        git_in(repo, "worktree", "remove", str(linked))
        git_in(repo, "checkout", "dev/1")
        assert self._detect(name, repo) == "true"
        git_in(repo, "checkout", "--detach")
        assert self._detect(name, repo) == "false"
        context = repo / ".claude" / "cw-context.json"
        context.parent.mkdir()
        context.write_text("{}")
        assert self._detect(name, repo) == "true"


class TestPhaseDocs:
    def test_capture_now_uses_the_extended_test(self) -> None:
        finalize = _cmd("auto-dev-finalize.md")
        capture = finalize[finalize.index("- **Capture now**") :].partition("\n")[0]
        assert (
            "(`.claude/cw-context.json` present, or the checkout is on"
            " `<branch-name>`)" in capture
        )

    def test_review_reads_the_plan_when_there_is_no_context(self) -> None:
        review = _flat(_cmd("auto-dev-review.md"))
        assert "add `--no-row-plan .cw/plan.md`" in review

    def _no_context_fix(self) -> str:
        raw = _cmd("auto-dev-review.md", raw=True)
        tag = "<!-- el: review.fix-in-session-without-context -->"
        return _flat(raw[raw.index(tag) :].split("\n\n")[0])

    def test_a_headless_run_with_no_context_still_stops(self) -> None:
        paragraph = self._no_context_fix()
        assert "**Headless:** stop and escalate BLOCK" in paragraph

    def test_an_in_session_fix_asks_before_the_agent_and_before_the_push(
        self,
    ) -> None:
        paragraph = self._no_context_fix()
        ask_agent = paragraph.index("ask the person before you spawn the fix agent")
        agent_commits = paragraph.index("The fix agent commits only and never pushes")
        ask_push = paragraph.index("ask the person before you push")
        push = paragraph.index("git push origin HEAD:refs/heads/<branch-name>")
        checks = paragraph.index("Only after that push")
        assert ask_agent < agent_commits < ask_push < push < checks

    def test_an_in_session_fix_off_the_branch_uses_an_isolated_checkout(
        self,
    ) -> None:
        paragraph = self._no_context_fix()
        assert "When the checkout is not on `<branch-name>`" in paragraph
        assert '`isolation: "worktree"`' in paragraph
        fetch = paragraph.index("`git fetch origin <branch-name>`")
        detach = paragraph.index("`git checkout --detach origin/<branch-name>`")
        assert fetch < detach < paragraph.index("before any edit")
        assert "from that tree" in paragraph

    def test_review_fixes_in_session_when_there_is_no_context(self) -> None:
        paragraph = self._no_context_fix()
        assert "no `.claude/cw-context.json`" in paragraph
        assert "record no handoff" in paragraph
        assert '`subagent_type: "general-purpose"`' in paragraph
        assert '`model: "sonnet"`' in paragraph
        assert "omit `isolation`" in paragraph
        assert "five" in paragraph
