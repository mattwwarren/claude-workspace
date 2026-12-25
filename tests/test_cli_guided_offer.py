"""Tests for ``cw guided offer|preview|apply|undo`` (``src/cw/cli/guided_offer.py``).

One offer after a complete run, a preview that writes nothing, and a save that a
person runs (#4424). The edits themselves are covered in
``tests/test_guided_automation.py``.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import shutil
import threading
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import guided as guided_mod
from cw.cli import guided_offer as offer_mod
from cw.cli import main
from cw.config import clients_file, load_state, orchestrator_config_file, save_state
from cw.dev_queue import save_dev_queue
from cw.events import read_events, record_event
from cw.guided_automation import work_in_flight
from cw.models import (
    DevQueueStore,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
)
from cw.onboarding import MergeDefault, MergeOutcome
from cw.setup_record import automation_record_path
from tests._clients_yaml import ClientSpec, pipeline_stages_extra, write_clients_yaml
from tests._shared.git_repos import git_in
from tests._shared.guided_run import (
    BRANCH,
    CLIENT,
    NO_CHECKS,
    NOT_GREEN,
    NOT_GREEN_IDS,
    PR_NUMBER,
    PR_URL,
    TICKET,
    UNREADABLE_CHECKS,
    GuidedRun,
    build_guided_run,
    checks_payload,
    error_text,
)
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests._tool_fakes import GhReply

_UNSET = {"value": None, "source": "default"}
_PLAN_AND_REVIEW = ("--automate", "plan", "--automate", "review")
_UNREADABLE = f"could not read the required checks of {PR_URL} with gh"
_UNREPORTED = (
    f"no required checks were reported for the PR head of {PR_URL}, so cw cannot tell"
    " whether the run was clean; a repository without CI gets no automation offer after"
    " a pull request run"
)
_NO_OFFER = (
    "no automation offer was claimed for this run; run cw guided offer"
    f" {TICKET} -c {CLIENT} first"
)
_NO_WORKTREE = (
    f"there is no linked worktree on {BRANCH}, so there is no offered run: the offer"
    " record is kept in that worktree's .cw/guided-state.json. Start a new guided run"
    f" with /guided-issue {TICKET}."
)


@pytest.fixture
def run(
    make_git_repo: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> GuidedRun:
    return build_guided_run(make_git_repo, tmp_path, monkeypatch)


@pytest.fixture
def offered(run: GuidedRun) -> GuidedRun:
    """A complete PR run whose offer was claimed."""
    run.through_finalize()
    assert run.ok("offer")["status"] == "offered"
    return run


def _edit_state(run: GuidedRun, **update: object) -> None:
    run.write_cw("guided-state.json", json.dumps({**run.state(), **update}))


def _refusal(run: GuidedRun) -> str:
    """The message of a refused offer, which must leave the offer unclaimed."""
    message = error_text(run.invoke("offer"))
    assert run.state().get("offered") is None
    return message


def _apply_args(run: GuidedRun, *choice: str) -> list[str]:
    """The arguments of the ``apply_command`` that preview prints."""
    command = shlex.split(run.ok("preview", *choice)["apply_command"])
    assert command[0] == "cw"
    return command[1:]


def _apply(run: GuidedRun, *choice: str) -> dict[str, Any]:
    result = CliRunner().invoke(main, _apply_args(run, *choice))
    assert result.exit_code == 0, result.output
    payload: dict[str, Any] = json.loads(result.stdout)
    return payload


def _config_events() -> list[dict[str, Any]]:
    return [
        event.payload
        for event in read_events()
        if event.type is OrchestratorEventType.LANE_CONFIG_CHANGED
    ]


def _queue(*rows: tuple[str, str, QueueItemStatus]) -> None:
    tasks = [
        _make_ticket_task(ticket_id=ticket, client=client, lane="default", status=state)
        for ticket, client, state in rows
    ]
    save_dev_queue(DevQueueStore(tasks=tasks))


def _sessions(client: str | None) -> None:
    state = load_state()
    state.sessions = (
        [_make_daemon_session(name="s1", client=client, status=SessionStatus.ACTIVE)]
        if client is not None
        else []
    )
    save_state(state)


class TestOfferEligibility:
    @pytest.mark.parametrize(
        "missing", ["intake", "result", "plan", "implement", "review", "finalize"]
    )
    def test_offer_refused_for_partial_run(self, run: GuidedRun, missing: str) -> None:
        """ADR-0027: a partial run is never offered automation."""
        run.through_finalize()
        _edit_state(run, **{missing: None})
        named = "intake" if missing == "result" else missing
        assert _refusal(run) == f"the run is not complete: {named} not recorded"

    def test_every_missing_phase_is_named(self, run: GuidedRun) -> None:
        run.through_plan()
        assert _refusal(run) == (
            "the run is not complete: implement, review, finalize not recorded"
        )

    @pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
    def test_offer_refused_for_failed_or_abandoned_run(
        self, run: GuidedRun, state: str
    ) -> None:
        """ADR-0027: a run whose PR was closed, or merged since, gets no offer."""
        run.through_finalize()
        run.gh.prs[0]["state"] = state
        assert _refusal(run) == (
            f"{PR_URL} is {state.lower()}; only an open pull request can be offered"
            " automation"
        )

    def test_refused_when_the_pr_moved(self, run: GuidedRun) -> None:
        run.through_finalize()
        recorded = run.head()
        run.gh.prs[0]["headRefOid"] = "b" * 40
        assert _refusal(run) == (
            f"{PR_URL} is at {'b' * 40}, not the recorded finalize commit {recorded}"
            " at the local tip"
        )

    def test_refused_when_the_run_moved_past_the_record(self, run: GuidedRun) -> None:
        run.through_finalize()
        recorded = run.head()
        tip = run.commit("late")
        assert f"not the recorded finalize commit {recorded}" in _refusal(run)
        run.gh.prs[0]["headRefOid"] = tip
        assert _refusal(run) == (
            f"{PR_URL} is at {tip}, not the recorded finalize commit {recorded} at the"
            " local tip"
        )

    def test_refused_when_armed(self, run: GuidedRun) -> None:
        run.through_finalize()
        run.gh.prs[0]["autoMergeRequest"] = {}
        assert _refusal(run) == f"auto-merge is armed on {PR_URL}"

    @pytest.mark.parametrize(
        ("verb", "message"),
        [("list", "could not list pull requests"), ("view", "could not read the head")],
    )
    def test_refused_when_the_pr_is_unreadable(
        self, run: GuidedRun, verb: str, message: str
    ) -> None:
        run.through_finalize()
        run.gh.reply("pr", verb, returncode=1)
        assert message in _refusal(run)

    def test_no_checks_refusal_is_distinct_from_unreadable_gh(
        self, run: GuidedRun
    ) -> None:
        run.through_finalize()
        run.gh.checks = UNREADABLE_CHECKS
        assert _refusal(run) == _UNREADABLE
        run.gh.checks = NO_CHECKS
        assert _refusal(run) == _UNREPORTED

    @pytest.mark.parametrize(("reply", "sentences"), NOT_GREEN, ids=NOT_GREEN_IDS)
    def test_offer_requires_green_required_checks(
        self, run: GuidedRun, reply: GhReply, sentences: list[str]
    ) -> None:
        """A check refusal does not stamp, so green checks are offered later."""
        run.through_finalize()
        run.gh.checks = reply
        expected = ". ".join(sentences)
        if "still pending" in expected:
            expected += (
                f". The offer is not used up: run cw guided offer {TICKET} -c {CLIENT}"
                " again once every required check has finished green."
            )

        message = _refusal(run)

        assert message == expected
        assert message not in {_UNREADABLE, _UNREPORTED}
        run.gh.checks = checks_payload("pass", "pass", "pass")
        assert run.ok("offer")["status"] == "offered"

    def test_refused_from_another_directory(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.through_finalize()
        monkeypatch.chdir(run.repo)
        assert _refusal(run) == f"run this from the worktree on {BRANCH}"


class TestLocalResult:
    @pytest.mark.parametrize("checks", [None, NO_CHECKS], ids=["green", "none"])
    def test_offer_allowed_for_local_result(
        self, run: GuidedRun, checks: GhReply | None
    ) -> None:
        run.through_local_review()
        if checks is not None:
            run.gh.checks = checks
        payload = run.ok("offer")
        assert (payload["status"], payload["result"]) == ("offered", "local")
        assert run.gh.calls == []

    def test_local_offer_without_origin_head(self, run: GuidedRun) -> None:
        write_clients_yaml(
            ClientSpec(CLIENT, workspace_path=run.repo, default_branch="main")
        )
        git_in(run.repo, "remote", "set-head", "origin", "--delete")
        run.through_local_review()
        payload = run.ok("offer")
        assert payload["status"] == "offered"
        assert payload["handoff"]["base"] == "main"

    def test_local_offer_requires_reviewed_tip_on_origin(self, run: GuidedRun) -> None:
        run.through_local_review()
        moved = f"the reviewed commit of {BRANCH} is not its current tip locally and on"
        reviewed = run.head()

        run.commit("late")
        assert _refusal(run) == f"{moved} origin"

        # The later commit is on both sides, but nobody reviewed it.
        git_in(run.worktree, "push", "origin", BRANCH)
        assert _refusal(run) == f"{moved} origin"
        git_in(run.worktree, "push", "--force", "origin", f"{reviewed}:{BRANCH}")

        # Origin moved while this clone's tracking ref still names the old tip.
        git_in(run.worktree, "push", "origin", BRANCH)
        git_in(run.worktree, "reset", "--hard", reviewed)
        git_in(run.repo, "update-ref", f"refs/remotes/origin/{BRANCH}", reviewed)
        assert _refusal(run) == f"{moved} origin"

        git_in(run.repo, "push", "origin", "--delete", BRANCH)
        assert _refusal(run) == f"{moved} origin"

    def test_an_unreachable_origin_is_refused(
        self, run: GuidedRun, tmp_path: Path
    ) -> None:
        run.through_local_review()
        git_in(run.repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
        assert "git ls-remote failed" in _refusal(run)


class TestOneOffer:
    def test_offer_claimed_once(self, offered: GuidedRun) -> None:
        stamp = offered.state()["offered"]
        again = offered.ok("offer")
        assert again == {
            "status": "already_offered",
            "ticket": TICKET,
            "client": CLIENT,
            "offered_at": stamp,
        }
        # A resumed run records again; the stamp and the answer stay.
        offered.ok("record", "--phase", "finalize")
        offered.ok("record", "--phase", "intake", "--result", "pr")
        assert offered.state()["offered"] == stamp
        assert offered.ok("offer")["status"] == "already_offered"

    def test_a_claimed_offer_reads_nothing_more(self, offered: GuidedRun) -> None:
        offered.gh.prs[0]["state"] = "MERGED"
        assert offered.ok("offer")["status"] == "already_offered"

    def test_a_second_offer_inside_the_first_wins(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.through_finalize()
        real = work_in_flight
        inner: list[str] = []

        def _nested(name: str) -> object:
            if not inner:
                inner.append("running")
                inner[0] = run.ok("offer")["status"]
            return real(name)

        monkeypatch.setattr(offer_mod, "work_in_flight", _nested)
        outer = run.ok("offer")
        assert (inner, outer["status"]) == (["offered"], "already_offered")
        assert outer["offered_at"] == run.state()["offered"]

    def test_concurrent_offers_claim_once(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.through_finalize()
        barrier = threading.Barrier(2)
        overlap = threading.Barrier(2)
        real = guided_mod._load_state
        claims: list[str | None] = []

        def _load(worktree: Path) -> guided_mod.GuidedState:
            state = real(worktree)
            # Without the lock both threads meet here, having read no stamp.
            with contextlib.suppress(threading.BrokenBarrierError):
                overlap.wait(timeout=0.3)
            return state

        monkeypatch.setattr(offer_mod, "_load_state", _load)

        def _claim(stamp: str) -> None:
            barrier.wait()
            claims.append(offer_mod._claim(run.worktree, stamp))

        threads = [threading.Thread(target=_claim, args=(s,)) for s in ("t1", "t2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        winner = run.state()["offered"]
        assert sorted(claims, key=lambda c: c is None) == [winner, None]

    def test_offer_not_yet_leaves_claim(self, run: GuidedRun) -> None:
        run.through_finalize()
        _queue(
            ("9", CLIENT, QueueItemStatus.PENDING),
            ("8", CLIENT, QueueItemStatus.FAILED),
            ("7", "other", QueueItemStatus.RUNNING),
        )
        message = (
            f"Work is in flight for client '{CLIENT}', so automation is not offered"
            f" yet. The offer is not used up: run cw guided offer {TICKET} -c {CLIENT}"
            " again once these rows and sessions have ended, while the pull request is"
            " still open."
        )

        assert run.ok("offer") == {
            "status": "not_yet",
            "ticket": TICKET,
            "client": CLIENT,
            "blocking": {
                "rows": [{"ticket_id": "9", "status": "pending", "lane": "default"}],
                "sessions": [],
            },
            "message": message,
        }

        _queue(("8", CLIENT, QueueItemStatus.FAILED))
        _sessions(CLIENT)
        assert run.ok("offer")["blocking"] == {
            "rows": [],
            "sessions": [{"name": "s1", "status": "active"}],
        }
        assert run.state()["offered"] is None

        _sessions("other")
        assert run.ok("offer")["status"] == "offered"

    def test_a_local_not_yet_names_no_pull_request(self, run: GuidedRun) -> None:
        run.through_local_review()
        _queue(("9", CLIENT, QueueItemStatus.PENDING))
        message = run.ok("offer")["message"]
        assert message.endswith("once these rows and sessions have ended.")


# The contract, written out: nothing is preselected.
_CHOICES = [
    {"id": "plan", "preview_args": ["--automate", "plan"], "selected": False},
    {"id": "implement", "preview_args": ["--automate", "implement"], "selected": False},
    {"id": "review", "preview_args": ["--automate", "review"], "selected": False},
    {"id": "finalize", "preview_args": ["--automate", "finalize"], "selected": False},
    {"id": "all", "preview_args": ["--all"], "selected": False},
    {"id": "keep", "preview_args": ["--keep"], "selected": False},
]


class TestOfferJson:
    @pytest.mark.parametrize("local", [False, True])
    def test_offer_json_shape(self, run: GuidedRun, local: bool) -> None:
        (run.worktree / "a.txt").write_text("x\n")
        git_in(run.worktree, "add", "a.txt")
        if local:
            run.through_local_review()
        else:
            run.through_finalize()
        stops = {
            "impl": _UNSET,
            "review": _UNSET,
            "finalize": {"finalize_gate": _UNSET, "signoff": _UNSET},
        }

        payload = run.ok("offer")

        diff_stat = payload["handoff"].pop("diff_stat")
        assert "a.txt | 1 +" in diff_stat
        warning = payload["merge_policy"].pop("warning")
        assert isinstance(warning, str)
        assert payload == {
            "status": "offered",
            "ticket": TICKET,
            "client": CLIENT,
            "result": "local" if local else "pr",
            "handoff": {
                "branch": BRANCH,
                "base": "main",
                "tip": run.head(),
                "pr_url": None if local else PR_URL,
                "pr_number": None if local else PR_NUMBER,
                "pr_state": None if local else "OPEN",
                "diff_command": f"git diff origin/main...{BRANCH}",
                "merge_command": f"git merge {BRANCH}" if local else None,
            },
            "merge_policy": {"auto_merge": "unset", "verified": False},
            "stops": {
                "client": CLIENT,
                "stops": stops,
                "lanes": [
                    {
                        "lane": "default",
                        "declared": False,
                        "stops": stops,
                        "warnings": [],
                    }
                ],
            },
            "choices": _CHOICES,
        }

    @pytest.mark.parametrize("value", ["false", "true", "unset", "unreadable"])
    def test_offer_shows_handoff_and_merge_policy(
        self, run: GuidedRun, value: str
    ) -> None:
        config = run.repo / ".claude" / "project-config.yaml"
        config.parent.mkdir()
        config.write_text(
            {"unset": "a: 1\n", "unreadable": "pr: [\n"}.get(
                value, f"pr:\n  auto_merge: {value}\n"
            )
        )
        run.through_finalize()
        warning = (
            "Warning: cw could not verify that a human merges in this repository"
            f" (pr.auto_merge is `{value}`, not false). Automating these stages does"
            " not change that setting, and a future pull request could merge without"
            " you."
        )
        verified = value == "false"
        assert run.ok("offer")["merge_policy"] == {
            "auto_merge": value,
            "verified": verified,
            "warning": None if verified else warning,
        }

    def test_a_failed_inspection_is_unreadable(
        self, run: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        run.through_finalize()

        def _failed(*_args: object, **_kwargs: object) -> MergeDefault:
            return MergeDefault(MergeOutcome.FAILED, cause="git", fix="x")

        monkeypatch.setattr(offer_mod, "inspect_merge_setting", _failed)
        policy = run.ok("offer")["merge_policy"]
        assert (policy["auto_merge"], policy["verified"]) == ("unreadable", False)


def test_automate_finalize_flags_unverified_merge_policy(run: GuidedRun) -> None:
    """ADR-0026: automating finalize neither hides nor changes who merges."""
    run.through_finalize()
    config = run.repo / ".claude" / "project-config.yaml"
    offer = run.ok("offer")
    assert offer["merge_policy"]["verified"] is False
    assert "could merge without you" in offer["merge_policy"]["warning"]
    write_clients_yaml(
        ClientSpec(CLIENT, workspace_path=run.repo, extra={"finalize_gate": "manual"})
    )
    args = _apply_args(run, "--automate", "finalize")
    before = len(run.gh.calls)
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert not config.exists()
    # Nothing that could arm or merge: apply does not talk to GitHub at all.
    assert run.gh.calls[before:] == []


class TestPreview:
    @pytest.mark.parametrize(
        "args",
        [
            (),
            ("--all", "--keep"),
            ("--automate", "plan", "--all"),
            ("--automate", "plan", "--keep"),
        ],
    )
    def test_preview_requires_a_selection(
        self, offered: GuidedRun, args: tuple[str, ...]
    ) -> None:
        result = offered.invoke("preview", *args)
        assert result.exit_code == 2
        assert "exactly one of --automate, --all or --keep" in result.stderr

    def test_dismissal_leaves_clients_yaml_bytes(self, run: GuidedRun) -> None:
        """ADR-0027: silence, or keeping the settings, changes nothing."""
        before = clients_file().read_bytes()
        run.through_finalize()
        run.ok("offer")
        assert clients_file().read_bytes() == before

        assert run.ok("preview", "--keep") == {
            "status": "dismissed",
            "ticket": TICKET,
            "client": CLIENT,
        }

        assert clients_file().read_bytes() == before
        assert not automation_record_path(CLIENT).exists()
        assert _config_events() == []

    def test_preview_json_shape(self, offered: GuidedRun) -> None:
        before = clients_file().read_bytes()
        payload = offered.ok("preview", "--automate", "review", "--automate", "plan")

        assert clients_file().read_bytes() == before
        diff = payload.pop("diff")
        assert "+    impl_gate: manual" in diff
        digest = payload.pop("digest")
        assert len(digest) == 64
        stops = payload.pop("stops_before"), payload.pop("stops_after")
        impl = [shown["stops"]["impl"] for shown in stops]
        assert impl == [_UNSET, {"value": "manual", "source": "client"}]
        assert payload == {
            "status": "preview",
            "ticket": TICKET,
            "client": CLIENT,
            "automate": ["plan", "review"],
            "path": str(clients_file()),
            "apply_command": (
                f"cw guided apply {TICKET} -c {CLIENT} --automate plan"
                f" --automate review --expect {digest}"
            ),
            "changes": [
                {"lane": None, "key": key, "before": None, "after": "manual"}
                for key in ("impl_gate", "finalize_gate")
            ],
            "still_stops": [],
            "unenforceable": [],
            "notes": [
                "A failed or cancelled ticket picks up these settings if it is requeued"
                " later.",
                "Ticket-level settings (--hold-finalize, --signoff, scope_hint: large)"
                " are not shown and still stop a ticket.",
                "cw spawn refuses the /auto-dev monolith for a client with impl_gate or"
                " review_gate.",
            ],
        }

    def test_unchanged(self, offered: GuidedRun) -> None:
        payload = offered.ok("preview", "--all")
        assert payload["status"] == "unchanged"
        assert payload["automate"] == ["plan", "implement", "review", "finalize"]
        assert (payload["diff"], payload["changes"]) == ("", [])
        assert (payload["digest"], payload["apply_command"]) == (None, None)

    def test_unenforceable(self, offered: GuidedRun) -> None:
        write_clients_yaml(
            ClientSpec(
                CLIENT,
                workspace_path=offered.repo,
                extra=pipeline_stages_extra("plan", "impl", "finalize"),
            )
        )
        payload = offered.ok("preview", "--automate", "implement")
        assert payload["status"] == "unenforceable"
        assert [(gap["key"], gap["reason"]) for gap in payload["unenforceable"]] == [
            ("review_gate", "absent"),
            ("finalize_gate", "no_review_stage"),
        ]
        assert (payload["digest"], payload["apply_command"]) == (None, None)
        assert payload["changes"]

    def test_the_all_choice_is_repeated_in_the_command(
        self, offered: GuidedRun
    ) -> None:
        write_clients_yaml(
            ClientSpec(
                CLIENT, workspace_path=offered.repo, extra={"impl_gate": "manual"}
            )
        )
        command = offered.ok("preview", "--all")["apply_command"]
        prefix = f"cw guided apply {TICKET} -c {CLIENT} --all --expect "
        assert command.startswith(prefix)


class TestApply:
    def test_apply_json_shape(self, offered: GuidedRun) -> None:
        # Recording any event seeds a missing file, so start from an existing one.
        settings = "default_signoff: none  # mine\n"
        orchestrator_config_file().parent.mkdir(parents=True, exist_ok=True)
        orchestrator_config_file().write_text(settings)
        payload = _apply(offered, *_PLAN_AND_REVIEW)

        after = payload.pop("stops_after")
        assert after["stops"]["finalize"]["finalize_gate"] == {
            "value": "manual",
            "source": "client",
        }
        assert payload == {
            "status": "applied",
            "ticket": TICKET,
            "client": CLIENT,
            "path": str(clients_file()),
            "changes": [
                {"lane": None, "key": key, "before": None, "after": "manual"}
                for key in ("impl_gate", "finalize_gate")
            ],
            "still_stops": [],
            "record_path": str(automation_record_path(CLIENT)),
            "undo_command": f"cw guided undo {TICKET} -c {CLIENT}",
            "events_emitted": 1,
        }
        assert orchestrator_config_file().read_text() == settings

    def test_a_repeated_apply_is_unchanged(self, offered: GuidedRun) -> None:
        args = _apply_args(offered, *_PLAN_AND_REVIEW)
        first, second = (CliRunner().invoke(main, args) for _ in range(2))
        assert first.exit_code == second.exit_code == 0
        payload = json.loads(second.stdout)
        assert payload["status"] == "unchanged"
        assert (payload["changes"], payload["events_emitted"]) == ([], 0)
        assert payload["undo_command"] == f"cw guided undo {TICKET} -c {CLIENT}"
        assert len(_config_events()) == 1

    def test_nothing_recorded_gives_no_undo_command(self, offered: GuidedRun) -> None:
        payload = offered.ok("apply", "--all", "--expect", "x")
        assert (payload["record_path"], payload["undo_command"]) == (None, None)

    @pytest.mark.parametrize("args", [(), ("--automate", "plan", "--all")])
    def test_a_choice_is_required(
        self, offered: GuidedRun, args: tuple[str, ...]
    ) -> None:
        result = offered.invoke("apply", *args, "--expect", "x")
        assert result.exit_code == 2
        assert "exactly one of --automate or --all" in result.stderr

    def test_expect_is_required(self, offered: GuidedRun) -> None:
        assert offered.invoke("apply", "--all").exit_code == 2

    @pytest.mark.parametrize("verb", ["preview", "apply"])
    def test_apply_requires_offer(self, run: GuidedRun, verb: str) -> None:
        run.through_finalize()
        before = clients_file().read_bytes()
        extra = ("--expect", "x") if verb == "apply" else ()
        assert error_text(run.invoke(verb, "--all", *extra)) == _NO_OFFER
        assert clients_file().read_bytes() == before

    def test_apply_requires_previewed_digest(self, offered: GuidedRun) -> None:
        args = _apply_args(offered, *_PLAN_AND_REVIEW)
        clients_file().write_text(clients_file().read_text() + "# edited\n")
        before = clients_file().read_bytes()
        message = error_text(CliRunner().invoke(main, args))
        assert "differs from the preview" in message
        assert clients_file().read_bytes() == before
        assert _config_events() == []

    def test_work_in_flight_is_an_error(self, offered: GuidedRun) -> None:
        args = _apply_args(offered, *_PLAN_AND_REVIEW)
        _queue(("9", CLIENT, QueueItemStatus.BLOCKED_ON_USER))
        assert "has work in flight" in error_text(CliRunner().invoke(main, args))
        assert _config_events() == []


class TestWhere:
    def test_preview_and_apply_run_from_outside_the_worktree(
        self, offered: GuidedRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = tmp_path / "elsewhere"
        plain.mkdir()
        monkeypatch.chdir(plain)
        assert _apply(offered, *_PLAN_AND_REVIEW)["status"] == "applied"
        assert "impl_gate: manual" in clients_file().read_text()

    @pytest.mark.parametrize("pruned", [True, False])
    def test_preview_and_apply_refused_without_worktree(
        self, offered: GuidedRun, monkeypatch: pytest.MonkeyPatch, pruned: bool
    ) -> None:
        monkeypatch.chdir(offered.repo)
        if pruned:
            git_in(offered.repo, "worktree", "remove", "--force", str(offered.worktree))
        else:
            shutil.rmtree(offered.worktree)
        before = clients_file().read_bytes()
        assert error_text(offered.invoke("preview", "--all")) == _NO_WORKTREE
        refused = offered.invoke("apply", "--all", "--expect", "x")
        assert error_text(refused) == _NO_WORKTREE
        assert clients_file().read_bytes() == before

    def test_undo_runs_after_the_worktree_is_removed(
        self, offered: GuidedRun, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = clients_file().read_bytes()
        _apply(offered, *_PLAN_AND_REVIEW)
        monkeypatch.chdir(tmp_path)
        git_in(offered.repo, "worktree", "remove", "--force", str(offered.worktree))
        assert offered.ok("undo")["status"] == "undone"
        assert clients_file().read_bytes() == before

    def test_apply_and_undo_refused_in_dispatch_worker(
        self, offered: GuidedRun
    ) -> None:
        args = _apply_args(offered, *_PLAN_AND_REVIEW)
        before = clients_file().read_bytes()
        context = offered.worktree / ".claude" / "cw-context.json"
        context.parent.mkdir(exist_ok=True)
        context.write_text('{"headless": true}')

        assert error_text(CliRunner().invoke(main, args)) == (
            "cw guided apply saves an operator's settings choice and is refused inside"
            " a dispatch worker."
        )
        for extra in ((), ("--dry-run",)):
            assert error_text(offered.invoke("undo", *extra)) == (
                "cw guided undo changes operator settings and is refused inside a"
                " dispatch worker."
            )
        assert clients_file().read_bytes() == before


class TestUndo:
    def test_undo_json_shape(self, offered: GuidedRun) -> None:
        _apply(offered, *_PLAN_AND_REVIEW)
        edited = clients_file().read_text().replace("    impl_gate: manual\n", "")
        clients_file().write_text(edited)
        clear: dict[str, list[object]] = {"rows": [], "sessions": []}
        expected = {
            "ticket": TICKET,
            "client": CLIENT,
            "path": str(clients_file()),
            "changes": [
                {
                    "lane": None,
                    "key": "finalize_gate",
                    "before": "manual",
                    "after": None,
                }
            ],
            "kept": [
                {
                    "lane": None,
                    "key": "impl_gate",
                    "current": None,
                    "expected": "manual",
                }
            ],
            "blocking": clear,
        }

        shown = offered.ok("undo", "--dry-run")
        assert "-    finalize_gate: manual" in shown.pop("diff")
        assert shown == {**expected, "status": "preview", "events_emitted": 0}
        assert clients_file().read_text() == edited

        undone = offered.ok("undo")
        assert "-    finalize_gate: manual" in undone.pop("diff")
        assert undone == {**expected, "status": "undone", "events_emitted": 1}

        assert offered.ok("undo") == {
            **expected,
            "status": "nothing_to_undo",
            "diff": "",
            "changes": [],
            "kept": [],
            "events_emitted": 0,
        }

    def test_an_unknown_client_is_refused(self, offered: GuidedRun) -> None:
        del offered
        result = CliRunner().invoke(main, ["guided", "undo", TICKET, "-c", "ghost"])
        assert "ghost" in error_text(result)


class TestEvents:
    def _with_lanes(self, run: GuidedRun) -> None:
        write_clients_yaml(
            ClientSpec(
                CLIENT,
                workspace_path=run.repo,
                lanes=[
                    {"name": "a", "impl_gate": "manual", "review_gate": "manual"},
                    {"name": "b", "impl_gate": "manual"},
                ],
            )
        )

    def test_apply_and_undo_events(self, offered: GuidedRun) -> None:
        self._with_lanes(offered)
        offered.ok("preview", "--keep")
        choice = ("--automate", "implement", "--automate", "review")
        offered.ok("preview", *choice)
        assert _config_events() == []

        assert _apply(offered, *choice)["events_emitted"] == 3

        off, on = ["manual", None], [None, "manual"]
        assert _config_events() == [
            {
                "client": CLIENT,
                "lane": "a",
                "changes": {"impl_gate": off, "review_gate": off},
            },
            {"client": CLIENT, "lane": "b", "changes": {"impl_gate": off}},
            {"client": CLIENT, "lane": None, "changes": {"finalize_gate": on}},
        ]

        offered.ok("undo", "--dry-run")
        assert len(_config_events()) == 3
        assert offered.ok("undo")["events_emitted"] == 3
        assert _config_events()[3:] == [
            {
                "client": CLIENT,
                "lane": "a",
                "changes": {"impl_gate": on, "review_gate": on},
            },
            {"client": CLIENT, "lane": "b", "changes": {"impl_gate": on}},
            {"client": CLIENT, "lane": None, "changes": {"finalize_gate": off}},
        ]

    def test_a_failed_emit_is_reported_and_the_rest_still_run(
        self, offered: GuidedRun, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._with_lanes(offered)
        args = _apply_args(offered, "--automate", "implement", "--automate", "review")
        lanes: list[object] = []

        def _record(kind: OrchestratorEventType, payload: dict[str, Any]) -> object:
            lanes.append(payload["lane"])
            if payload["lane"] in ("a", None):
                msg = "inbox full"
                raise OSError(msg)
            return record_event(kind, payload)

        monkeypatch.setattr("cw.cli.config_cmds.record_event", _record)

        message = error_text(CliRunner().invoke(main, args))

        assert lanes == ["a", "b", None]
        assert f"The change to lane 'a' of client '{CLIENT}' WAS applied" in message
        assert (
            f"The change to client '{CLIENT}' WAS applied (finalize_gate: (unset) ->"
            ' "manual")'
        ) in message
        assert "lane 'b'" not in message
        assert "finalize_gate: manual" in clients_file().read_text()
        assert automation_record_path(CLIENT).exists()
        assert [event["lane"] for event in _config_events()] == ["b"]
