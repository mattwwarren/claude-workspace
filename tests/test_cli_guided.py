"""Tests for ``cw guided`` (``src/cw/cli/guided.py``).

Every command runs in process against a sandbox repository with a linked
ticket worktree, a bare origin and a stateful fake ``gh``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import guided as guided_mod
from cw.cli import main
from cw.config import dev_queue_file
from cw.exceptions import CwError
from cw.gh import AGENT_COMMENT_MARKER
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.guided_run import (
    BRANCH,
    CLIENT,
    NO_CHECKS,
    NOT_GREEN,
    NOT_GREEN_IDS,
    TICKET,
    TRAILER,
    UNREADABLE_CHECKS,
    GuidedRun,
    build_guided_run,
    checks_payload,
    error_text,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

    from tests._tool_fakes import GhReply


@pytest.fixture
def run(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> GuidedRun:
    return build_guided_run(make_git_repo, tmp_path, monkeypatch)


def _refused(result: Result, text: str) -> None:
    assert result.exit_code != 0
    assert text in result.stderr


def _declare_base(run: GuidedRun, branch: str) -> None:
    """Register the client with an explicit ``default_branch``."""
    write_clients_yaml(
        ClientSpec(CLIENT, workspace_path=run.repo, default_branch=branch)
    )


def _unset_origin_head(repo: Path) -> None:
    git_in(repo, "remote", "set-head", "origin", "--delete")


def _origin_head(repo: Path) -> str:
    """``origin/HEAD``'s target, or ``""`` when it is unset."""
    ref = "refs/remotes/origin/HEAD"
    return git_in(repo, "for-each-ref", "--format=%(symref)", ref)


class TestStatusNext:
    def test_no_linked_worktree(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(run.repo)
        git_in(run.repo, "worktree", "remove", str(run.worktree))
        payload = run.status()
        assert payload["next"] == "worktree"
        assert payload["cw_files"] == []

    def test_main_checkout_on_the_branch_is_not_a_linked_worktree(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(run.repo)
        git_in(run.repo, "worktree", "remove", str(run.worktree))
        git_in(run.repo, "checkout", BRANCH)
        assert run.status()["next"] == "worktree"

    def test_new_worktree_starts_at_intake_with_every_key(self, run: GuidedRun) -> None:
        tip = run.head()
        assert run.status() == {
            "branch": BRANCH,
            "base": "main",
            "local_tip": tip,
            "origin_tip": None,
            "unpushed": 0,
            "impl_trailer": False,
            "pr": None,
            "cw_files": [],
            "recorded": {
                "intake": None,
                "plan": None,
                "implement": None,
                "review": None,
                "finalize": None,
            },
            "result": None,
            "unreviewed_commits": 0,
            "next": "intake",
        }

    def test_stop_between_snapshot_and_no_arm_resumes_at_intake(
        self, run: GuidedRun
    ) -> None:
        run.write_cw("context.json", "{}")
        payload = run.status()
        assert payload["cw_files"] == ["context.json"]
        assert payload["next"] == "intake"

    def test_recorded_intake_goes_to_plan(self, run: GuidedRun) -> None:
        recorded = run.ok("record", "--phase", "intake", "--result", "pr")
        assert recorded == {"phase": "intake", "sha": run.head()}
        payload = run.status()
        assert payload["next"] == "plan"
        assert payload["result"] == "pr"

    def test_recorded_plan_goes_to_implement_only_with_the_plan_file(
        self, run: GuidedRun
    ) -> None:
        run.through_plan()
        assert run.status()["next"] == "implement"
        (run.worktree / ".cw" / "plan.md").unlink()
        assert run.status()["next"] == "plan"

    def test_plan_file_without_a_recorded_plan_stays_at_plan(
        self, run: GuidedRun
    ) -> None:
        run.ok("record", "--phase", "intake", "--result", "pr")
        run.write_cw("plan.md")
        assert run.status()["next"] == "plan"

    def test_commit_on_top_of_the_trailer_keeps_impl_trailer(
        self, run: GuidedRun
    ) -> None:
        run.through_plan()
        run.commit(f"feat: x\n\n{TRAILER}")
        run.commit("fix: gate")
        payload = run.status()
        assert payload["impl_trailer"] is True
        assert payload["unpushed"] == 2
        assert payload["next"] == "implement"

    def test_a_different_stage_trailer_is_not_impl_complete(
        self, run: GuidedRun
    ) -> None:
        run.commit("feat: x\n\nAuto-Dev-Stage: other")
        assert run.status()["impl_trailer"] is False

    def test_stop_after_the_push_and_before_the_record(self, run: GuidedRun) -> None:
        run.through_plan()
        run.commit(f"feat: x\n\n{TRAILER}")
        run.ok("push")
        payload = run.status()
        assert payload["next"] == "implement"
        assert payload["impl_trailer"] is True
        assert payload["unpushed"] == 0
        assert payload["origin_tip"] == payload["local_tip"] == run.head()

    def test_recorded_implement_goes_to_review(self, run: GuidedRun) -> None:
        run.through_implement()
        assert run.status()["next"] == "review"

    def test_unpushed_commit_after_implement_goes_to_review(
        self, run: GuidedRun
    ) -> None:
        run.through_review()
        run.commit("fix: review")
        payload = run.status()
        assert payload["next"] == "review"
        assert payload["unpushed"] == 1
        assert payload["unreviewed_commits"] == 1

    def test_rewritten_branch_no_longer_counts_as_implemented(
        self, run: GuidedRun
    ) -> None:
        run.through_implement()
        git_in(run.worktree, "reset", "--hard", "HEAD~1")
        run.commit("other work")
        assert run.status()["next"] == "implement"

    def test_reviewed_tip_goes_to_finalize(self, run: GuidedRun) -> None:
        run.through_review()
        payload = run.status()
        assert payload["next"] == "finalize"
        assert payload["unreviewed_commits"] == 0

    def test_reviewed_tip_with_a_local_result(self, run: GuidedRun) -> None:
        run.through_review()
        run.ok("record", "--phase", "intake", "--result", "local")
        payload = run.status()
        assert payload["next"] == "local_result"
        assert payload["result"] == "local"

    def test_origin_ahead_of_the_reviewed_tip_is_not_finalize(
        self, run: GuidedRun
    ) -> None:
        run.through_review()
        run.commit("someone else")
        git_in(run.worktree, "push", "origin", BRANCH)
        git_in(run.worktree, "reset", "--hard", "HEAD~1")
        assert run.status()["next"] == "review"

    def test_open_pr_reports_unreviewed_commits(self, run: GuidedRun) -> None:
        run.through_review()
        reviewed = run.head()
        url = run.gh.add_pr(7, BRANCH, reviewed)
        payload = run.status()
        assert payload["next"] == "finalize_open_pr"
        assert payload["pr"] == {
            "number": 7,
            "url": url,
            "state": "OPEN",
            "head": reviewed,
        }
        assert payload["unreviewed_commits"] == 0
        run.commit("late")
        payload = run.status()
        assert payload["next"] == "finalize_open_pr"
        assert payload["unreviewed_commits"] == 1

    def test_open_pr_wins_over_a_newer_closed_one(self, run: GuidedRun) -> None:
        run.gh.add_pr(7, BRANCH, run.head())
        run.gh.add_pr(8, BRANCH, run.head(), state="CLOSED")
        payload = run.status()
        assert payload["pr"]["number"] == 7
        assert payload["next"] == "finalize_open_pr"

    @pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
    def test_finished_pr_stops(self, run: GuidedRun, state: str) -> None:
        run.through_review()
        run.gh.add_pr(7, BRANCH, run.head(), state=state)
        assert run.status()["next"] == "stop"

    def test_unreviewed_commits_count_the_branch_when_nothing_was_reviewed(
        self, run: GuidedRun
    ) -> None:
        run.commit()
        run.commit()
        assert run.status()["unreviewed_commits"] == 2


class TestStatusFailures:
    def test_pr_list_failure_exits_non_zero(self, run: GuidedRun) -> None:
        run.gh.reply("pr", "list", returncode=1)
        _refused(run.invoke("status"), "could not list pull requests")

    def test_pr_head_failure_exits_non_zero(self, run: GuidedRun) -> None:
        run.gh.add_pr(7, BRANCH, run.head())
        run.gh.reply("pr", "view", returncode=1)
        _refused(run.invoke("status"), "could not read the head of")

    def test_no_pr_makes_no_gh_call(self, run: GuidedRun) -> None:
        assert run.ok("status", "--no-pr")["pr"] is None
        assert run.gh.calls == []

    def test_unset_origin_head(self, run: GuidedRun) -> None:
        git_in(run.repo, "remote", "set-head", "origin", "--delete")
        _refused(run.invoke("status"), "git remote set-head origin --auto")

    @pytest.mark.parametrize(
        "text", ["not json", '{"unknown": 1}', '{"result": "maybe"}', "\xff"]
    )
    def test_malformed_state_file(self, run: GuidedRun, text: str) -> None:
        run.write_cw("guided-state.json").write_bytes(text.encode("latin-1"))
        _refused(run.invoke("status"), "guided-state.json")

    def test_recorded_sha_missing_from_the_repository(self, run: GuidedRun) -> None:
        run.write_cw("guided-state.json", json.dumps({"implement": "a" * 40}))
        _refused(run.invoke("status"), "guided-state.json")

    def test_git_that_cannot_run(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _hang(*_args: object, **_kwargs: object) -> object:
            cmd = "git"
            raise subprocess.TimeoutExpired(cmd, 1)

        monkeypatch.setattr(guided_mod, "run_git", _hang)
        _refused(run.invoke("status"), "git worktree could not run")

    def test_unknown_client(self, run: GuidedRun) -> None:
        del run
        result = CliRunner().invoke(main, ["guided", "status", TICKET, "-c", "nope"])
        assert result.exit_code == 1
        assert "nope" in result.stderr


class TestBaseBranch:
    """``origin/HEAD``, else the client's declared ``default_branch`` (#4567)."""

    def test_unset_origin_head_uses_the_declared_branch(self, run: GuidedRun) -> None:
        git_in(run.repo, "push", "origin", "main:trunk")
        _declare_base(run, "trunk")
        _unset_origin_head(run.repo)
        assert run.status()["base"] == "trunk"
        assert _origin_head(run.repo) == ""

    def test_origin_head_wins_over_the_declared_branch(self, run: GuidedRun) -> None:
        git_in(run.repo, "push", "origin", "main:trunk")
        _declare_base(run, "trunk")
        assert run.status()["base"] == "main"

    def test_a_declared_branch_absent_from_origin_is_refused(
        self, run: GuidedRun
    ) -> None:
        _declare_base(run, "trunk")
        _unset_origin_head(run.repo)
        _refused(run.invoke("status"), "git remote set-head origin --auto")

    def test_record_works_without_origin_head(self, run: GuidedRun) -> None:
        _declare_base(run, "main")
        _unset_origin_head(run.repo)
        run.through_review()
        assert run.status()["next"] == "finalize"
        assert _origin_head(run.repo) == ""


class TestRecord:
    @pytest.mark.parametrize("phase", ["implement", "review"])
    def test_refuses_unpushed_commits(self, run: GuidedRun, phase: str) -> None:
        run.through_plan()
        run.commit()
        before = (run.worktree / ".cw" / "guided-state.json").read_text()
        _refused(run.invoke("record", "--phase", phase), "cw guided push")
        assert (run.worktree / ".cw" / "guided-state.json").read_text() == before

    def test_intake_requires_a_result(self, run: GuidedRun) -> None:
        _refused(run.invoke("record", "--phase", "intake"), "--result")

    def test_result_is_refused_on_other_phases(self, run: GuidedRun) -> None:
        _refused(run.invoke("record", "--phase", "plan", "--result", "pr"), "--result")

    def test_keeps_earlier_phases(self, run: GuidedRun) -> None:
        run.through_plan()
        recorded = run.status()["recorded"]
        assert recorded["intake"] == recorded["plan"] == run.head()

    def test_ticket_hash_prefix_is_the_same_ticket(self, run: GuidedRun) -> None:
        args = ["guided", "record", f"#{TICKET}", "-c", CLIENT, "--phase", "intake"]
        result = CliRunner().invoke(main, [*args, "--result", "pr"])
        assert result.exit_code == 0, result.output
        assert run.status()["next"] == "plan"

    @pytest.mark.parametrize(
        "args",
        [("record", "--phase", "intake", "--result", "pr"), ("push",)],
        ids=["record", "push"],
    )
    def test_refuses_another_checkout(
        self,
        run: GuidedRun,
        monkeypatch: pytest.MonkeyPatch,
        args: tuple[str, ...],
    ) -> None:
        monkeypatch.chdir(run.repo)
        _refused(run.invoke(*args), f"run this from the worktree on {BRANCH}")
        assert run.origin_tip() == ""


_NO_OFFER = "only an open pull request completes a run, so there is no automation offer"


class TestRecordFinalize:
    """The finalize record is what makes a PR run complete (#4424)."""

    def _record(self, run: GuidedRun) -> Result:
        return run.invoke("record", "--phase", "finalize")

    def _refusal(self, run: GuidedRun) -> str:
        message = error_text(self._record(run))
        assert run.status()["recorded"]["finalize"] is None
        return message

    def test_records_an_open_unarmed_green_pr(self, run: GuidedRun) -> None:
        run.through_finalize()
        assert run.status()["recorded"]["finalize"] == run.head()
        # A recorded finalize changes no resume decision.
        assert run.status()["next"] == "finalize_open_pr"

    def test_the_state_lock_is_not_listed(self, run: GuidedRun) -> None:
        run.through_plan()
        assert (run.worktree / ".cw" / "guided-state.lock").exists()
        assert run.status()["cw_files"] == ["guided-state.json", "plan.md"]

    def test_a_lock_that_cannot_be_made_is_reported(self, run: GuidedRun) -> None:
        cw_dir = run.worktree / ".cw"
        shutil.rmtree(cw_dir, ignore_errors=True)
        cw_dir.write_text("in the way")
        result = run.invoke("record", "--phase", "plan")
        assert error_text(result) == f"could not create {cw_dir}: File exists"

    @pytest.mark.parametrize("local", [True, False])
    def test_refused_without_a_pr_result(self, run: GuidedRun, local: bool) -> None:
        if local:
            run.through_local_review()
        assert self._refusal(run) == (
            "finalize is recorded only for a run that ends in a pull request"
        )
        assert run.gh.calls == [
            call for call in run.gh.calls if call[1:3] != ["pr", "checks"]
        ]

    def test_refused_without_a_pr(self, run: GuidedRun) -> None:
        run.through_review()
        assert self._refusal(run) == f"there is no pull request for {BRANCH}"

    @pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
    def test_refused_for_a_finished_pr(self, run: GuidedRun, state: str) -> None:
        run.through_review()
        url = run.gh.add_pr(7, BRANCH, run.head(), state=state)
        assert self._refusal(run) == f"{url} is {state.lower()}; {_NO_OFFER}"

    def test_finalize_record_refused_for_merged_pr(self, run: GuidedRun) -> None:
        """The merged PR is named even when its branch is deleted and pruned."""
        run.through_review()
        url = run.gh.add_pr(7, BRANCH, run.head(), state="MERGED")
        git_in(run.repo, "push", "origin", "--delete", BRANCH)
        git_in(run.repo, "fetch", "--prune", "origin")
        assert self._refusal(run) == f"{url} is merged; {_NO_OFFER}"

    def test_refused_for_an_armed_pr(self, run: GuidedRun) -> None:
        run.through_review()
        url = run.gh.add_pr(7, BRANCH, run.head())
        run.gh.prs[0]["autoMergeRequest"] = {}
        assert self._refusal(run) == f"auto-merge is armed on {url}"

    def test_refused_when_the_pr_is_at_another_commit(self, run: GuidedRun) -> None:
        run.through_review()
        reviewed = run.head()
        url = run.gh.add_pr(7, BRANCH, reviewed)
        tip = run.commit("late")
        assert self._refusal(run) == f"{url} is at {reviewed}, not the local tip {tip}"

    def test_refused_when_the_commit_is_not_on_origin(self, run: GuidedRun) -> None:
        run.through_review()
        run.gh.add_pr(7, BRANCH, run.commit("late"))
        assert "cw guided push" in self._refusal(run)

    def test_unreadable_and_unreported_checks_differ(self, run: GuidedRun) -> None:
        run.through_review()
        url = run.gh.add_pr(7, BRANCH, run.head())
        run.gh.checks = UNREADABLE_CHECKS
        assert self._refusal(run) == (
            f"could not read the required checks of {url} with gh"
        )
        run.gh.checks = NO_CHECKS
        message = self._refusal(run)
        assert message == (
            f"no required checks were reported for the PR head of {url}, so cw cannot"
            " tell whether the run was clean; a repository without CI gets no"
            " automation offer after a pull request run"
        )
        assert "gh" not in message.replace(url, "").split()

    @pytest.mark.parametrize(("reply", "sentences"), NOT_GREEN, ids=NOT_GREEN_IDS)
    def test_finalize_record_requires_green_required_checks(
        self, run: GuidedRun, reply: GhReply, sentences: list[str]
    ) -> None:
        run.through_review()
        run.gh.add_pr(7, BRANCH, run.head())
        run.gh.checks = reply
        expected = ". ".join(sentences)
        if "still pending" in expected:
            expected += (
                ". The offer is not used up: once every required check has finished"
                f" green, run cw guided record {TICKET} -c {CLIENT} --phase finalize,"
                f" then cw guided offer {TICKET} -c {CLIENT} again."
            )

        assert self._refusal(run) == expected

        run.gh.checks = checks_payload("pass", "skipping", "pass")
        assert self._record(run).exit_code == 0
        assert run.ok("offer")["status"] == "offered"


class TestPush:
    def test_twice_updates_the_origin_once(self, run: GuidedRun) -> None:
        sha = run.commit()
        assert run.ok("push") == {"pushed": True, "skipped": False, "sha": sha}
        assert run.origin_tip() == sha
        assert run.ok("push") == {"pushed": False, "skipped": True, "sha": sha}
        reflog = git_in(run.worktree, "reflog", "show", f"origin/{BRANCH}")
        assert len(reflog.splitlines()) == 1

    def test_push_default_upstream_never_moves_the_base_branch(
        self, run: GuidedRun
    ) -> None:
        """A branch cut from ``origin/main`` tracks it until told otherwise."""
        git_in(run.repo, "config", "push.default", "upstream")
        git_in(run.worktree, "branch", "--set-upstream-to=origin/main")
        base = git_in(run.repo, "ls-remote", "origin", "refs/heads/main")
        sha = run.commit()

        assert run.ok("push")["pushed"] is True

        assert git_in(run.repo, "ls-remote", "origin", "refs/heads/main") == base
        assert run.origin_tip() == sha

    def test_a_skipped_push_runs_no_git_push(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.commit()
        run.ok("push")

        def _refuse(*_args: object, **_kwargs: object) -> object:
            pytest.fail("a skipped push must not run git push or its hooks")

        monkeypatch.setattr(guided_mod, "run_git_unbounded", _refuse)
        assert run.ok("push")["skipped"] is True

    def test_push_that_landed_without_a_tracking_ref_is_skipped(
        self, run: GuidedRun
    ) -> None:
        """The first push landed but this clone never learned of it."""
        sha = run.commit()
        run.ok("push")
        git_in(run.worktree, "update-ref", "-d", f"refs/remotes/origin/{BRANCH}")
        assert run.ok("push")["skipped"] is True
        assert run.status()["origin_tip"] == sha

    def test_diverged_origin_is_never_forced(self, run: GuidedRun) -> None:
        theirs = run.commit("theirs")
        run.ok("push")
        git_in(run.worktree, "reset", "--hard", "HEAD~1")
        run.commit("ours")
        _refused(run.invoke("push"), "git push failed")
        assert run.origin_tip() == theirs

    def test_unreachable_origin_pushes_nothing(
        self, run: GuidedRun, tmp_path: Path
    ) -> None:
        run.commit()
        gone = str(tmp_path / "gone.git")
        git_in(run.repo, "remote", "set-url", "origin", gone)
        _refused(run.invoke("push"), "git ls-remote failed")


def _body(run: GuidedRun, text: str, name: str = "comment.md") -> str:
    return str(run.write_cw(name, text))


def _switch_check(*args: str) -> dict[str, object]:
    result = CliRunner().invoke(main, ["guided", "switch-check", *args])
    assert result.exit_code == 0, result.output
    payload: dict[str, object] = json.loads(result.stdout)
    return payload


class TestSwitchCheck:
    """Whether the current directory can take the ticket branch in place."""

    @pytest.fixture
    def harness(self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch) -> GuidedRun:
        run.throwaway_worktree(monkeypatch)
        return run

    def _refusal(self, run: GuidedRun) -> list[str]:
        payload = run.ok("switch-check")
        assert payload["allowed"] is False
        reasons: list[str] = payload["reasons"]
        return reasons

    def test_clean_throwaway_branch_is_allowed(self, harness: GuidedRun) -> None:
        payload = harness.ok("switch-check")
        assert payload == {
            "worktree": str(harness.worktree.resolve()),
            "current": "worktree-x",
            "branch": BRANCH,
            "base": "main",
            "branch_exists": False,
            "holder": None,
            "allowed": True,
            "reasons": [],
        }

    def test_a_branch_behind_the_base_is_allowed(self, harness: GuidedRun) -> None:
        git_in(harness.repo, "commit", "--allow-empty", "-m", "upstream")
        git_in(harness.repo, "push", "origin", "main")
        assert harness.ok("switch-check")["allowed"] is True

    def test_a_detached_head_with_no_commits_is_allowed(
        self, harness: GuidedRun
    ) -> None:
        git_in(harness.worktree, "checkout", "--detach")
        payload = harness.ok("switch-check")
        assert (payload["current"], payload["allowed"]) == (None, True)

    def test_an_existing_local_branch_with_commits_is_allowed(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.commit()
        run.throwaway_worktree(monkeypatch, keep_branch=True)
        payload = run.ok("switch-check")
        assert (payload["branch_exists"], payload["allowed"]) == (True, True)

    def test_a_branch_only_on_origin_exists(self, harness: GuidedRun) -> None:
        git_in(harness.repo, "push", "origin", f"main:refs/heads/{BRANCH}")
        assert harness.ok("switch-check")["branch_exists"] is True

    def test_its_own_linked_worktree_on_the_branch_is_not_a_holder(
        self, run: GuidedRun
    ) -> None:
        payload = run.ok("switch-check")
        assert (payload["current"], payload["holder"]) == (BRANCH, None)
        assert payload["allowed"] is True

    def test_no_client_uses_the_default_prefix(self, harness: GuidedRun) -> None:
        write_clients_yaml()
        payload = _switch_check(TICKET)
        assert (payload["branch"], payload["allowed"]) == (BRANCH, True)

    def test_a_client_prefix_names_the_branch(self, harness: GuidedRun) -> None:
        write_clients_yaml(
            ClientSpec(
                CLIENT,
                workspace_path=harness.repo,
                extra={"feature_branch_prefix": "topic"},
            )
        )
        assert harness.ok("switch-check")["branch"] == f"topic/{TICKET}"

    def test_a_hash_prefixed_ticket_names_the_same_branch(
        self, harness: GuidedRun
    ) -> None:
        assert _switch_check(f"#{TICKET}")["branch"] == BRANCH

    def test_the_context_file_alone_is_not_a_change(self, harness: GuidedRun) -> None:
        harness.write_cw("context.json", "{}")
        assert harness.ok("switch-check")["allowed"] is True

    def test_the_main_checkout_is_refused(
        self, harness: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(harness.repo)
        assert self._refusal(harness) == ["this directory is the main checkout"]

    def test_a_modified_tracked_file_is_refused(self, harness: GuidedRun) -> None:
        commit_tracked_file(harness.repo, "tracked.py")
        git_in(harness.repo, "push", "origin", "main")
        git_in(harness.worktree, "merge", "--ff-only", "main")
        (harness.worktree / "tracked.py").write_text("x = 2\n", encoding="utf-8")
        assert self._refusal(harness) == ["1 uncommitted file(s): tracked.py"]

    def test_an_untracked_file_is_named(self, harness: GuidedRun) -> None:
        (harness.worktree / "new").mkdir()
        (harness.worktree / "new" / "file.py").write_text("x\n", encoding="utf-8")
        assert self._refusal(harness) == ["1 uncommitted file(s): new/file.py"]

    def test_at_most_five_files_are_named(self, harness: GuidedRun) -> None:
        for index in range(7):
            (harness.worktree / f"f{index}").write_text("x\n", encoding="utf-8")
        assert self._refusal(harness) == ["7 uncommitted file(s): f0, f1, f2, f3, f4"]

    @pytest.mark.parametrize("detach", [False, True])
    def test_a_commit_beyond_the_base_is_refused(
        self, harness: GuidedRun, detach: bool
    ) -> None:
        if detach:
            git_in(harness.worktree, "checkout", "--detach")
        harness.commit()
        assert self._refusal(harness) == [
            "HEAD has 1 commit(s) that origin/main does not have"
        ]

    def test_a_branch_held_by_another_worktree_is_refused(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        run.throwaway_worktree(monkeypatch, keep_branch=True)
        other = tmp_path / "other-wt"
        git_in(run.repo, "worktree", "add", str(other), BRANCH)
        payload = run.ok("switch-check")
        assert payload["holder"] == str(other.resolve())
        assert payload["reasons"] == [
            f"{BRANCH} is checked out in the worktree {other.resolve()}"
        ]

    def test_a_branch_held_by_the_main_checkout_is_refused(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.throwaway_worktree(monkeypatch, keep_branch=True)
        git_in(run.repo, "checkout", BRANCH)
        payload = run.ok("switch-check")
        assert payload["holder"] == str(run.repo.resolve())
        assert payload["reasons"] == [
            f"the main checkout holds {BRANCH}: {run.repo.resolve()}"
        ]

    def test_the_main_checkout_on_the_branch_is_its_own_holder(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(run.repo)
        git_in(run.repo, "worktree", "remove", str(run.worktree))
        git_in(run.repo, "checkout", BRANCH)
        payload = run.ok("switch-check")
        assert payload["holder"] == str(run.repo.resolve())
        assert payload["reasons"] == [
            "this directory is the main checkout",
            f"the main checkout holds {BRANCH}: {run.repo.resolve()}",
        ]

    @pytest.mark.parametrize(
        "name",
        ["guided-state.json", "plan.md", "plan-draft.md", "deferred-findings.md"],
    )
    def test_a_file_from_an_earlier_run_is_refused(
        self, harness: GuidedRun, name: str
    ) -> None:
        harness.write_cw(name)
        assert self._refusal(harness) == [
            f".cw/ holds files from an earlier run: {name}"
        ]

    def test_every_reason_is_listed(self, harness: GuidedRun) -> None:
        harness.commit()
        (harness.worktree / "new.py").write_text("x\n", encoding="utf-8")
        harness.write_cw("plan.md")
        assert len(self._refusal(harness)) == 3

    def test_outside_a_git_worktree(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        outside = tmp_path / "plain"
        outside.mkdir()
        monkeypatch.chdir(outside)
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
        _refused(run.invoke("switch-check"), "inside a git worktree")

    def test_without_origin_head(self, harness: GuidedRun) -> None:
        git_in(harness.repo, "remote", "set-head", "origin", "--delete")
        _refused(harness.invoke("switch-check"), "origin/HEAD is not set")

    def test_without_origin_head_a_client_names_the_base(
        self, harness: GuidedRun
    ) -> None:
        git_in(harness.repo, "push", "origin", "main:trunk")
        _declare_base(harness, "trunk")
        _unset_origin_head(harness.repo)
        assert harness.ok("switch-check")["base"] == "trunk"
        # Without -c there is no client to name the base.
        result = CliRunner().invoke(main, ["guided", "switch-check", TICKET])
        _refused(result, "origin/HEAD is not set")
        assert _origin_head(harness.repo) == ""

    def test_a_client_of_another_repository(
        self, harness: GuidedRun, make_git_repo: Callable[..., Path]
    ) -> None:
        other = make_git_repo("other")
        write_clients_yaml(ClientSpec(CLIENT, workspace_path=other))
        result = harness.invoke("switch-check")
        _refused(result, str(other))
        assert str(harness.worktree.resolve()) in result.stderr

    def test_after_the_switch_the_run_continues_here(self, harness: GuidedRun) -> None:
        assert harness.status()["next"] == "worktree"
        git_in(harness.worktree, "switch", "--no-track", "-c", BRANCH, "origin/main")
        assert harness.status()["next"] == "intake"
        harness.ok("record", "--phase", "intake", "--result", "pr")


class TestComment:
    def test_body_twice_posts_once(self, run: GuidedRun) -> None:
        path = _body(run, "## Plan\n\nthe plan\n")
        first = run.ok("comment", "--kind", "body", "--body-file", path)
        assert first["present"] is False
        assert first["posted"] is True
        second = run.ok("comment", "--kind", "body", "--body-file", path)
        assert second == {"present": True, "posted": False, "url": first["url"]}
        assert len(run.gh.thread) == 1
        assert AGENT_COMMENT_MARKER in str(run.gh.thread[0]["body"])

    def test_body_already_carrying_the_marker_is_the_same_body(
        self, run: GuidedRun
    ) -> None:
        run.ok("comment", "--kind", "body", "--body-file", _body(run, "the plan"))
        marked = _body(run, f"the plan\n\n{AGENT_COMMENT_MARKER}\n", "marked.md")
        again = run.ok("comment", "--kind", "body", "--body-file", marked)
        assert again["present"] is True

    def test_different_body_posts_again(self, run: GuidedRun) -> None:
        for text in ("one", "two"):
            run.ok("comment", "--kind", "body", "--body-file", _body(run, text))
        assert len(run.gh.thread) == 2

    def test_body_is_redacted_before_it_is_posted(self, run: GuidedRun) -> None:
        path = _body(run, f"see {run.worktree}/src/x.py")
        run.ok("comment", "--kind", "body", "--body-file", path)
        assert "see <worktree>/src/x.py" in str(run.gh.thread[0]["body"])
        assert run.ok("comment", "--kind", "body", "--body-file", path)["present"]

    def test_long_body_posts_only_the_missing_part(self, run: GuidedRun) -> None:
        path = _body(run, "line of text\n" * 8000)
        run.ok("comment", "--kind", "body", "--body-file", path)
        parts = len(run.gh.thread)
        assert parts > 1
        lost = run.gh.thread.pop()
        again = run.ok("comment", "--kind", "body", "--body-file", path)
        assert again["posted"] is True
        assert len(run.gh.thread) == parts
        assert run.gh.thread[-1]["body"] == lost["body"]

    def test_a_person_quoting_the_text_does_not_count(self, run: GuidedRun) -> None:
        run.gh.thread.append({"url": "u", "body": "the plan"})
        path = _body(run, "the plan")
        assert run.ok("comment", "--kind", "body", "--body-file", path)["posted"]

    def test_pr_link_twice_posts_once(self, run: GuidedRun) -> None:
        url = f"{run.gh.REPO_URL}/pull/12"
        args = ("comment", "--kind", "pr-link", "--url", url, "--body-file")
        assert run.ok(*args, _body(run, f"PR: {url}"))["posted"] is True
        second = run.ok(*args, _body(run, f"Pull request opened: {url}"))
        assert second["present"] is True
        assert len(run.gh.thread) == 1

    def test_pr_link_does_not_match_a_longer_number(self, run: GuidedRun) -> None:
        for number in (123, 12):
            url = f"{run.gh.REPO_URL}/pull/{number}"
            path = _body(run, f"PR: {url}")
            payload = run.ok(
                "comment", "--kind", "pr-link", "--url", url, "--body-file", path
            )
            assert payload["posted"] is True
        assert len(run.gh.thread) == 2

    def test_fetch_failure_posts_nothing(self, run: GuidedRun) -> None:
        run.gh.reply("issue", "view", returncode=1)
        path = _body(run, "x")
        result = run.invoke("comment", "--kind", "body", "--body-file", path)
        _refused(result, "nothing was posted")
        assert run.gh.thread == []
        assert not [call for call in run.gh.calls if call[1:3] == ["issue", "comment"]]

    def test_failed_post_says_what_may_be_public(self, run: GuidedRun) -> None:
        run.gh.reply("issue", "comment", returncode=1)
        path = _body(run, "x")
        result = run.invoke("comment", "--kind", "body", "--body-file", path)
        _refused(result, "post_failed")

    @pytest.mark.parametrize(
        ("extra", "message"),
        [
            (("--kind", "pr-link"), "--url"),
            (("--kind", "body", "--url", "https://x/pull/1"), "--url"),
            (("--kind", "pr-link", "--url", "https://x/pull/1"), "does not contain"),
        ],
    )
    def test_url_misuse(
        self, run: GuidedRun, extra: tuple[str, ...], message: str
    ) -> None:
        result = run.invoke("comment", *extra, "--body-file", _body(run, "text"))
        _refused(result, message)
        assert run.gh.thread == []

    @pytest.mark.parametrize("text", [None, "  \n"])
    def test_missing_or_empty_body(self, run: GuidedRun, text: str | None) -> None:
        path = str(run.worktree / "absent.md") if text is None else _body(run, text)
        result = run.invoke("comment", "--kind", "body", "--body-file", path)
        _refused(result, "body file")
        assert run.gh.calls == []

    def test_non_numeric_ticket_is_refused_on_github(self, run: GuidedRun) -> None:
        path = _body(run, "x")
        args = ["guided", "comment", "https://github.com/o/r/issues/1", "-c", CLIENT]
        result = CliRunner().invoke(
            main, [*args, "--kind", "body", "--body-file", path]
        )
        _refused(result, "issue number")
        assert run.gh.calls == []

    def test_other_tracker_needs_the_fetched_comments(self, run: GuidedRun) -> None:
        config = run.repo / ".claude" / "project-config.yaml"
        config.parent.mkdir()
        config.write_text("tracking:\n  primary:\n    system: linear\n")
        path = _body(run, "x")
        result = run.invoke("comment", "--kind", "body", "--body-file", path)
        _refused(result, "--comments-json")
        assert run.gh.calls == []


class TestCommentsJson:
    def _ask(self, run: GuidedRun, comments: str, body: str = "the plan") -> Result:
        fetched = str(run.write_cw("comments.json", comments))
        return run.invoke(
            "comment",
            "--kind",
            "body",
            "--body-file",
            _body(run, body),
            "--comments-json",
            fetched,
        )

    @pytest.mark.parametrize("present", [True, False])
    def test_answers_without_posting(self, run: GuidedRun, present: bool) -> None:
        text = "the plan" if present else "other"
        body = f"{text}\n\n{AGENT_COMMENT_MARKER}"
        result = self._ask(run, json.dumps([{"body": body, "url": "u1"}]))
        assert json.loads(result.stdout) == {
            "present": present,
            "posted": False,
            "url": "u1" if present else None,
        }
        assert run.gh.calls == []

    def test_every_emitted_part_of_a_split_comment_is_found(
        self, run: GuidedRun
    ) -> None:
        source = _body(run, "line of text\n" * 8000)
        out_dir = run.worktree / ".cw" / "guided-comment"
        args = ["post-comment", TICKET, "-c", CLIENT, "--body-file", source]
        emitted = CliRunner().invoke(
            main, [*args, "--emit-only", "--out-dir", str(out_dir)]
        )
        assert emitted.exit_code == 0, emitted.output
        parts = sorted(out_dir.glob("part-*.md"))
        assert len(parts) > 1
        posted = [
            {
                "body": f"{part.read_text(encoding='utf-8')}\n\n{AGENT_COMMENT_MARKER}",
                "url": part.name,
            }
            for part in parts
        ]
        fetched = str(run.write_cw("comments.json", json.dumps(posted)))

        for part in parts:
            payload = run.ok(
                "comment",
                "--kind",
                "body",
                "--body-file",
                str(part),
                "--comments-json",
                fetched,
            )
            assert payload == {"present": True, "posted": False, "url": part.name}

    @pytest.mark.parametrize("text", ["nope", "{}", "[1]", '[{"body": 1}]'])
    def test_malformed_list(self, run: GuidedRun, text: str) -> None:
        _refused(self._ask(run, text), "comments.json")


def test_no_command_touches_the_dev_queue(run: GuidedRun) -> None:
    run.through_review()
    run.ok("comment", "--kind", "body", "--body-file", _body(run, "x"))
    run.status()
    run.ok("switch-check")
    assert not dev_queue_file().exists()


def test_unwritable_state_file_is_a_cw_error(run: GuidedRun) -> None:
    (run.worktree / ".cw").write_text("a file, not a directory")
    with pytest.raises(CwError, match=r"guided-state\.json"):
        guided_mod._save_state(run.worktree, guided_mod.GuidedState())
