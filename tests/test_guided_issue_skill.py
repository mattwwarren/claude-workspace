"""Text pins for the ``/guided-issue`` skill and the phase docs it relies on.

These pin the instructions: phase order, a stop before each outward effect, host
change and decision, one answer per stop and the overrides. They do not show that
a model obeys them. The detection fences of the phase docs are run in bash against
a sandbox.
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

# Every command the skill's fences may contain, by whether it needs a stop: these
# leave the machine or change host setup.
_STOPPED = (
    "cw init ",
    "cw guided push ",
    "cw guided comment ",
    "gh label create ",
    "gh issue create ",
)
# These write only local state or run bookkeeping, so they run without a stop.
_LOCAL = (
    "git fetch origin",
    "git switch ",
    "git worktree add ",
    "printf ",
    "cw worktree setup ",
    "cw ticket snapshot ",
    "<finalize-script> no-arm set ",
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

# Every stopped fence in document order, with the stop that releases it.
_FENCE_STOPS = [
    ("cw init", "client"),
    ("cw guided comment", "plan-comment"),
    ("cw guided push", "implement-push"),
    ("cw guided push", "review-push"),
    ("cw guided comment", "review-comment"),
    ("gh label create", "debt-label"),
    ("gh issue create", "debt-file"),
    ("cw guided push", "finalize-push"),
    ("cw guided comment", "pr-link"),
    ("cw guided push", "ci-push"),
]

# Every local fence in document order; none may vanish or gain a stop.
_LOCAL_FENCES = [
    "git fetch origin",
    "git switch",
    "git worktree add",
    "printf",
    "cw worktree setup",
    "cw ticket snapshot",
    "<finalize-script> no-arm set",
    "<finalize-script> no-arm set",
]

# Stop names in document order, by phase.
_STOPS = {
    "1. Intake": ["client"],
    "2. Plan": ["plan-comment"],
    "3. Implement": ["implement-push"],
    "4. Review": ["review-push", "fix-cap", "review-comment"],
    "5. Finalize": [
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

# Why each stop exists: the three reasons a run may stop.
_OUTWARD_STOPS = {
    "plan-comment",
    "implement-push",
    "review-push",
    "review-comment",
    "debt-label",
    "debt-file",
    "finalize-push",
    "pr-create",
    "pr-body",
    "monitor",
    "pr-link",
    "ci-push",
}
_HOST_STOPS = {"client", "automate-apply"}
_DECISION_STOPS = {"review-debt", "fix-cap"}
_REMOVED_STOPS = (
    "intake-start",
    "worktree",
    "exclude",
    "worktree-setup",
    "snapshot",
    "no-arm",
    "plan-start",
    "implement-start",
    "review-start",
    "review-fix",
    "finalize-start",
    "finalize-no-arm",
)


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
    """Whether one fence line needs a stop; an unlisted command fails."""
    if "--comments-json" in command:
        return False
    if command.startswith(_STOPPED):
        return True
    assert command.startswith(_LOCAL + _NO_STOP), f"classify this command: {command}"
    return False


def _fences_with_lead() -> list[tuple[str, list[str]]]:
    """Each fence's text before it (from the last heading) and its command lines."""
    doc = _doc()
    found: list[tuple[str, list[str]]] = []
    previous_end = 0
    for match in _FENCE.finditer(doc):
        lead = doc[previous_end : match.start()]
        previous_end = match.end()
        headings = list(_HEADING.finditer(lead))
        if headings:
            lead = lead[headings[-1].start() :]
        found.append((lead, match.group(1).strip().splitlines()))
    return found


class TestShape:
    def test_frontmatter(self) -> None:
        _, frontmatter, _ = _doc().split("---", 2)
        meta = yaml.safe_load(frontmatter)
        assert meta["name"] == "guided-issue"
        assert meta["argument-hint"] == "<ticket-id>"
        assert (
            "stopping for your go before anything leaves this machine, changes host"
            " setup or needs your decision" in meta["description"]
        )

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

    def test_every_stopped_fence_has_its_own_stop_just_before_it(self) -> None:
        used: list[tuple[str, str]] = []
        for lead, commands in _fences_with_lead():
            if any(_needs_stop(line) for line in commands):
                assert len(commands) == 1, commands
                stops = _STOP.findall(lead)
                prefix = next(p for p in _STOPPED if commands[0].startswith(p))
                assert stops, commands
                used.append((prefix.strip(), stops[-1]))
        # Explicit, so a fence cannot borrow a stop that has no fence of its own.
        assert used == _FENCE_STOPS

    def test_no_stop_precedes_a_local_fence(self) -> None:
        local: list[str] = []
        for lead, commands in _fences_with_lead():
            matched = [p for p in _LOCAL if commands[0].startswith(p)]
            if matched:
                assert _STOP.findall(lead) == [], commands
                local.append(matched[0].strip())
        assert local == _LOCAL_FENCES

    def test_every_stop_is_outward_host_or_decision(self) -> None:
        reasons = _OUTWARD_STOPS | _HOST_STOPS | _DECISION_STOPS
        assert set(_STOP.findall(_doc())) == reasons

    def test_removed_stops_are_gone(self) -> None:
        flat = _flat(_doc())
        for name in _REMOVED_STOPS:
            assert name not in _STOP.findall(_doc())
            assert f"`{name}` stop" not in flat, name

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

    def test_the_switch_report_names_both_branches(self) -> None:
        assert (
            "report the directory, the old branch or detached commit, the new branch,"
            " and that the old branch is kept" in _flat(self._where())
        )

    def test_the_directory_is_checked_before_the_switch(self) -> None:
        where = self._where()
        check = where.index("cw guided switch-check")
        switch = where.index("\ngit switch --no-track --no-overwrite-ignore -c")
        assert check < switch
        assert "Switch only when `allowed` is true." in _flat(where[check:switch])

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
    def test_base_comes_from_cw_guided(self) -> None:
        rules = _flat(_sections()["Rules"])
        placeholders = rules[rules.index("Placeholders:") :]
        assert (
            "`<base>` is, once the client is registered, the `base` that"
            " `cw guided status` or `switch-check` prints." in placeholders
        )
        assert (
            "Do not read it from `origin/HEAD` or `.claude/cw-context.json`"
            in placeholders
        )
        assert (
            "At the `client` stop, before any client is registered, `<base>` is the"
            " branch `origin/HEAD` points to; when that is unset, ask the person which"
            " branch it is. Show it in that stop's preview." in placeholders
        )

    def test_one_answer_releases_one_stop(self) -> None:
        rules = _flat(_sections()["Rules"])
        assert "**One answer releases exactly one stop.**" in rules
        assert "Anything other than a clear go means stop." in rules
        assert (
            "**A stop precedes anything that leaves this machine, changes host setup"
            " or needs your decision.**" in rules
        )
        assert "**Each remote write has its own stop:**" in rules

    def test_a_step_with_no_stop_or_question_is_reported(self) -> None:
        rules = _flat(_sections()["Rules"])
        assert "**Report, do not ask.**" in rules
        assert (
            "A step with no STOP, and with no phase-doc question left after the list"
            " below, runs at once." in rules
        )
        assert "one line says what ran, the result and what is next" in rules
        for title in _STOPS:
            if title[0].isdigit():
                assert "**Report:**" in _sections()[title], title

    def test_overridden_prompts_are_listed(self) -> None:
        rules = _flat(_sections()["Rules"])
        listed = rules[rules.index("**Phase-doc prompts this skill replaces.**") :]
        for prompt in (
            "Checkpoint 1, plan approval",
            "Checkpoint 2, large-scope implementation approval",
            "Interactive-only adjudication gates",
            "Step 3b ask before the fix agent",
            "Step 3b ask before the push",
            "Step 3b.5 cycle-5 question",
            'Step 4b ship summary, "Create PR"',
            "Step 4d step 2a, unfiled deferrals",
            '`/prep-pr` "Commit them now"',
        ):
            assert prompt in listed, prompt
        assert "Every other question in a phase doc" not in _flat(_doc())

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


class TestPreviews:
    """What a removed stop showed is now shown at the stop guarding the effect."""

    def _block(self, title: str, stop: str) -> str:
        section = _sections()[title]
        block = section[section.index(f"**STOP `{stop}`.**") :]
        return _flat(block.split("\n\n")[0])

    def test_the_implement_push_shows_the_agents_work(self) -> None:
        preview = self._block("3. Implement", "implement-push")
        for shown in (
            "what the implementation agent was given",
            "the diff stat",
            "the test output",
        ):
            assert shown in preview

    def test_the_plan_comment_shows_the_plan_and_its_bounds(self) -> None:
        preview = self._block("2. Plan", "plan-comment")
        for shown in (
            "`.cw/plan.md`",
            "the files in scope",
            "the forbidden areas",
            "the acceptance test",
        ):
            assert shown in preview

    def test_the_review_push_shows_findings_and_decisions(self) -> None:
        preview = self._block("4. Review", "review-push")
        assert "the findings they fix" in preview
        assert "those rejected or deferred with reasons" in preview

    def test_the_pr_create_preview_points_at_the_pr_body_stop(self) -> None:
        preview = self._block("5. Finalize", "pr-create")
        assert (
            "the section is not in this body yet and is added next at the `pr-body`"
            " stop" in preview
        )

    def test_the_publish_question_explains_the_marker_and_waits(self) -> None:
        intake = _sections()["1. Intake"]
        publish = _flat(intake.split("### Publish, or keep the result local\n")[1])
        question = publish[: publish.index("no-arm set")]
        assert "a no-arm marker" in question
        assert "end the turn and wait" in question

    def test_finalize_requires_the_marker_before_a_push(self) -> None:
        finalize = _sections()["5. Finalize"]
        before = _flat(finalize[: finalize.index("cw guided push")])
        assert 'require `"marked": true` before any push or PR' in before

    def test_the_fix_cap_is_a_decision_stop(self) -> None:
        block = self._block("4. Review", "fix-cap")
        for said in (
            "the cap of five fix cycles",
            "Preview: the finding, and what the five cycles already tried.",
            "Ask: another cycle, or end the run.",
            "without a clear go",
            "report the finding",
            "do not record Review",
        ):
            assert said in block, said
        for banned in ("skip ticket", "abort pipeline"):
            assert banned not in _flat(_doc())

    def test_a_hygiene_fix_stops_only_for_remote_writes(self) -> None:
        intake = _flat(_sections()["1. Intake"])
        assert "The agent run and local commits of a fix take no stop." in intake
        assert (
            "Each remote write inside a fix takes its own stop: every push and every"
            " reply comment." in intake
        )
        assert "Each fix the person picks in Step H2" not in intake

    def test_the_armed_check_reads_the_pushed_branch(self) -> None:
        rules = _flat(_sections()["Rules"])
        command = "`gh pr view <pushed-branch> --json autoMergeRequest`"
        assert command in rules
        assert "`<branch-name>` for this ticket" in rules
        assert "that PR's `headRefName` for a fix to another PR" in rules
        assert "Before every push while a PR exists" not in rules
        intake = _flat(_sections()["1. Intake"])
        assert command in intake
        assert "`headRefName`" in intake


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
            "When `cw_files` already contains `plan.md`, do not rerun planning: do"
            " **review and write** from [Plan](#2-plan) on the file, then go to the"
            " `plan-comment` stop, then record." in start
        )
        # The sequence is stated once, in Plan; resume only refers to it.
        assert "1e" not in start

    def test_review_and_write_is_stated_once(self) -> None:
        plan = _flat(_sections()["2. Plan"])
        assert (
            "**Review and write** means: run Steps 1e and 1f, then from Step 1g run"
            " only the tier re-verification and the write of `.cw/plan.md`. The"
            " written file carries the signoff markers. Do this before every"
            " `plan-comment` stop." in plan
        )
        assert "Do not ask at Checkpoint 1. Do **review and write**" in plan
        assert _flat(_doc()).count("Steps 1e and 1f") == 1

    def test_a_resumed_plan_is_reviewed_before_the_stop(self) -> None:
        start = _flat(_sections()["Start here, every time"])
        assert (
            "Step 1f skips a station whose marker is current, so a reviewed plan"
            " reaches the stop unchanged." in start
        )
        assert "with the file unchanged" not in start

    def test_plan_is_not_posted_before_the_plan_comment_stop(self) -> None:
        plan = _flat(_sections()["2. Plan"])
        assert (
            "from Step 1g run only the tier re-verification and the write of"
            " `.cw/plan.md`." in plan
        )
        assert (
            "Do not make Step 1g's tracker post there: the post happens at the"
            " `plan-comment` stop, with the `cw guided comment` command below, not"
            " with the tracker directly." in plan
        )
        assert "1f and 1g" not in plan
        assert plan.count("with the tracker directly") == 1

    def test_an_adjusted_plan_is_reviewed_again_before_the_stop(self) -> None:
        plan = _flat(_sections()["2. Plan"])
        assert (
            'On "adjust", first remove both the `plan-spec-reviewed` and'
            " `plan-soundness-reviewed` marker lines from `.cw/plan.md`. Then"
            " re-plan, do **review and write** again, and only then show this stop"
            " again." in plan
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
        assert "Before every push to a branch that has a PR" in rules
        assert "`gh pr view <pushed-branch> --json autoMergeRequest`" in rules
        assert "after the go" in rules
        assert "turn auto-merge off themselves on that PR's page" in rules
        assert "Push nothing to that branch until it is null." in rules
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
