"""Tests for ``cw guided`` (``src/cw/cli/guided.py``).

Every command runs in process against a sandbox repository with a linked
ticket worktree, a bare origin and a stateful fake ``gh``.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import guided as guided_mod
from cw.cli import main
from cw.config import dev_queue_file
from cw.exceptions import CwError
from cw.gh import AGENT_COMMENT_MARKER
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.git_repos import add_bare_origin, git_in
from tests._tool_fakes import StatefulGhCli

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

CLIENT = "acme"
TICKET = "123"
BRANCH = f"dev/{TICKET}"
TRAILER = "Auto-Dev-Stage: impl-complete"


@dataclass
class GuidedRun:
    """A client repository, its ticket worktree and the fake ``gh``."""

    repo: Path
    worktree: Path
    gh: StatefulGhCli

    def invoke(self, *args: str) -> Result:
        """``cw guided <verb> 123 -c acme <rest>`` in process."""
        verb, *rest = args
        return CliRunner().invoke(main, ["guided", verb, TICKET, "-c", CLIENT, *rest])

    def ok(self, *args: str) -> dict[str, Any]:
        result = self.invoke(*args)
        assert result.exit_code == 0, result.output
        payload: dict[str, Any] = json.loads(result.stdout)
        return payload

    def status(self) -> dict[str, Any]:
        return self.ok("status")

    def commit(self, message: str = "work") -> str:
        git_in(self.worktree, "commit", "--allow-empty", "-m", message)
        return self.head()

    def head(self) -> str:
        return git_in(self.worktree, "rev-parse", "HEAD")

    def origin_tip(self) -> str:
        """The branch tip in the bare origin itself, or ``""``."""
        out = git_in(self.repo, "ls-remote", "origin", f"refs/heads/{BRANCH}")
        return out.split()[0] if out else ""

    def write_cw(self, name: str, text: str = "x\n") -> Path:
        path = self.worktree / ".cw" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def through_plan(self) -> None:
        self.ok("record", "--phase", "intake", "--result", "pr")
        self.write_cw("plan.md")
        self.ok("record", "--phase", "plan")

    def through_implement(self) -> None:
        self.through_plan()
        self.commit(f"feat: x\n\n{TRAILER}")
        self.ok("push")
        self.ok("record", "--phase", "implement")

    def through_review(self) -> None:
        self.through_implement()
        self.ok("record", "--phase", "review")


def build_guided_run(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> GuidedRun:
    """The client repo, its bare origin and a linked worktree on the branch."""
    repo = make_git_repo("ws")
    add_bare_origin(repo)
    git_in(repo, "remote", "set-head", "origin", "main")
    worktree = tmp_path / "ticket-wt"
    git_in(repo, "worktree", "add", "-b", BRANCH, str(worktree))
    write_clients_yaml(ClientSpec(CLIENT, workspace_path=repo))
    monkeypatch.chdir(worktree)
    gh = StatefulGhCli()
    gh.install(monkeypatch)
    return GuidedRun(repo, worktree, gh)


@pytest.fixture
def run(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> GuidedRun:
    return build_guided_run(make_git_repo, tmp_path, monkeypatch)


def _refused(result: Result, text: str) -> None:
    assert result.exit_code != 0
    assert text in result.stderr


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
    assert not dev_queue_file().exists()


def test_unwritable_state_file_is_a_cw_error(run: GuidedRun) -> None:
    (run.worktree / ".cw").write_text("a file, not a directory")
    with pytest.raises(CwError, match=r"guided-state\.json"):
        guided_mod._save_state(run.worktree, guided_mod.GuidedState())
