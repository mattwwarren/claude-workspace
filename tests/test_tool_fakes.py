"""Tests for ``tests/_tool_fakes.py`` -- the shared external-tool fakes (#3078).

Every shell shim is run for real from ``tmp_path/bin``, which sits inside the
test root, so the tool launch guard lets it through. The in-process fakes are
driven directly. The "no private duplicate" scan walks every ``tests/*.py``
with ``ast`` so a re-grown private copy of a shared fake fails here.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import cw.executor.codex
import cw.executor.core
import cw.native_daemon
import cw.stage_verification.finalize_gates as gates_module
import cw.stage_verification.finalize_merge_gate as merge_gate_module
from cw.codex_runner import CodexRunResult
from cw.gh import GhFailure
from cw.sprint import GhClient, GhSurface
from cw.stage_verification.finalize_result import FinalizeTurnDocument
from tests import _changelog_repair_helpers, _tool_fakes
from tests._shared.source_scan import mentions_identifier
from tests._tool_fakes import (
    ARM_VIEW_ARMED,
    ARM_VIEW_OPEN,
    FINALIZE_COMMENT_ID,
    GH_UNAUTHENTICATED,
    AbsentToolCli,
    FakeCwCli,
    FakeGh,
    FakeGhCli,
    FakeGhComment,
    FakePostCommentGh,
    FinalizeGhCli,
    GhReply,
    ReadyGh,
    RecordingShim,
    ScriptedCodexRunner,
    ScriptStub,
    any_call,
    assert_gh_calls,
    fake_claude_cli,
    fake_opencode_cli,
    fake_pre_commit_cli,
    fake_uv_cli,
    finalize_describe_reply,
    finalize_document,
    finalize_turn_result,
    gh_calls,
    path_with_stub,
    prepend_to_path,
    read_calls,
    restore_real_run,
    shim_env,
    signoff_render_echo,
    station_findings_doc,
    stdin_contains,
    stub_cw_cli,
    stub_gh,
    stub_gh_arm,
    stub_gh_ci,
    stub_gh_issue_create,
    stub_gh_issue_list,
    stub_gh_recording,
    stub_prep_pr_finalize,
    stub_uv_by_cwd,
    write_bin_stub,
)

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
_HOME = "tests/_tool_fakes.py"

# Every shared fake or shim helper whose private copy must not reappear: the
# moved names plus the private spellings they used to carry.
_SHARED_NAMES = frozenset(
    {
        "FakeGh",
        "stub_gh_api",
        "stub_gh_api_routes",
        "_FakeGh",
        "_ReadyGh",
        "ReadyGh",
        "write_bin_stub",
        "path_with_stub",
        "prepend_to_path",
        "_make_fake_binary",
        "stub_gh",
        "stub_gh_recording",
        "stub_gh_arm",
        "stub_gh_ci",
        "gh_calls",
        "shim_env",
        "assert_gh_calls",
        "_stub_gh",
        "_stub_gh_recording",
        "_stub_gh_arm",
        "_stub_gh_ci",
        "_stub_gh_create",
        "_stub_gh_issue_list",
        "_write_bin_stub",
        "_shim_env",
        "_gh_calls",
        "_assert_gh_calls",
        "ScriptedCodexRunner",
        "_ScriptedCodexRunner",
        "marked_parts",
        "tracker_io_refresh_result",
        "tracker_io_turn_result",
        "codex_usage_stdout",
        "finalize_document",
        "finalize_turn_result",
        "finalize_describe_reply",
        "FinalizeGhCli",
        "stub_prep_pr_finalize",
        "stub_cw_cli",
        "stub_uv_by_cwd",
        "_finalize_document",
        "_finalize_turn_result",
        "_stub_prep_pr_finalize",
        "_stub_cw_cli",
    }
)


def _run(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)


class TestShellShims:
    def test_write_bin_stub_writes_an_executable_in_bin(self, tmp_path: Path) -> None:
        bin_dir = write_bin_stub(tmp_path, "tool", "#!/bin/sh\necho hi\n")

        assert bin_dir == tmp_path / "bin"
        assert os.access(bin_dir / "tool", os.X_OK)
        assert _run(["tool"], shim_env(bin_dir)).stdout == "hi\n"

    def test_stub_gh_prints_stdout_and_exits(self, tmp_path: Path) -> None:
        bin_dir = stub_gh(tmp_path, exit_code=3, stdout="$NOT_EXPANDED\n")

        result = _run(["gh", "issue", "list"], shim_env(bin_dir))

        assert result.returncode == 3
        assert result.stdout == "$NOT_EXPANDED\n"

    def test_stub_gh_recording_records_argv_and_scripts_exits(
        self, tmp_path: Path
    ) -> None:
        bin_dir = stub_gh_recording(tmp_path, view_exit=1, create_exit=4)
        env = shim_env(bin_dir)

        assert _run(["gh", "release", "view", "v1 x"], env).returncode == 1
        assert _run(["gh", "release", "create", "v1"], env).returncode == 4
        assert _run(["gh", "pr", "list"], env).returncode == 0

        assert gh_calls(bin_dir) == [
            ["release", "view", "v1 x"],
            ["release", "create", "v1"],
            ["pr", "list"],
        ]
        assert_gh_calls(bin_dir, gh_calls(bin_dir))

    def test_gh_calls_is_empty_before_any_launch(self, tmp_path: Path) -> None:
        assert gh_calls(stub_gh_recording(tmp_path)) == []

    def test_stub_gh_arm_replays_steps_and_updates_the_view(
        self, tmp_path: Path
    ) -> None:
        bin_dir = stub_gh_arm(tmp_path, [(1, "boom", None), (0, "", ARM_VIEW_ARMED)])
        env = shim_env(bin_dir)

        assert _run(["gh", "pr", "view"], env).stdout == ARM_VIEW_OPEN
        first = _run(["gh", "pr", "merge"], env)
        assert (first.returncode, first.stderr) == (1, "boom")
        assert _run(["gh", "pr", "merge"], env).returncode == 0
        assert _run(["gh", "pr", "view"], env).stdout == ARM_VIEW_ARMED
        assert len(gh_calls(bin_dir)) == 4

    def test_stub_gh_ci_serves_the_ci_reads_from_canned_data(
        self, tmp_path: Path
    ) -> None:
        run = {"name": "ci", "status": "completed", "conclusion": "success"}
        status = {"context": "legacy", "state": "pending"}
        pr = {"headRefOid": "a" * 40, "baseRefName": "main", "state": "OPEN"}
        bin_dir = stub_gh_ci(tmp_path, pr=pr, check_runs=[run], statuses=[status])
        env = shim_env(bin_dir)
        runs_path = f"repos/o/r/commits/{'a' * 40}/check-runs"
        status_path = f"repos/o/r/commits/{'a' * 40}/status"

        view = _run(["gh", "pr", "view", "7", "--json", "headRefOid"], env)
        runs = _run(["gh", "api", "-X", "GET", runs_path, "-f", "per_page=100"], env)
        statuses = _run(["gh", "api", "-X", "GET", status_path], env)

        assert json.loads(view.stdout) == pr
        assert json.loads(runs.stdout) == {"total_count": 1, "check_runs": [run]}
        assert json.loads(statuses.stdout) == {"total_count": 1, "statuses": [status]}
        assert _run(["gh", "pr", "merge", "7"], env).returncode == 2
        assert len(gh_calls(bin_dir)) == 4

    def test_stub_gh_ci_none_makes_that_read_fail(self, tmp_path: Path) -> None:
        bin_dir = stub_gh_ci(tmp_path, pr=None, check_runs=None, statuses=[])
        env = shim_env(bin_dir)

        assert _run(["gh", "pr", "view", "7"], env).returncode == 1
        assert _run(["gh", "api", "-X", "GET", "x/check-runs"], env).returncode == 1
        ok = _run(["gh", "api", "-X", "GET", "x/status"], env)
        assert json.loads(ok.stdout) == {"total_count": 0, "statuses": []}

    def test_stub_gh_ci_serves_the_required_check_reads(self, tmp_path: Path) -> None:
        rules = [{"type": "required_status_checks", "ruleset_id": 1}]
        ruleset = {"id": 1, "current_user_can_bypass": "never"}
        branch = {"protected": False}
        bin_dir = stub_gh_ci(
            tmp_path,
            pr=None,
            check_runs=None,
            statuses=None,
            branch_rules=rules,
            ruleset=ruleset,
            branch=branch,
        )
        env = shim_env(bin_dir)

        def read(path: str) -> object:
            return json.loads(_run(["gh", "api", "-X", "GET", path], env).stdout)

        # rules/branches also matches the plain branches route: order matters.
        assert read("repos/o/r/rules/branches/main") == rules
        assert read("repos/o/r/rulesets/1") == ruleset
        assert read("repos/o/r/branches/main") == branch

    def test_stub_gh_ci_required_check_reads_fail_by_default(
        self, tmp_path: Path
    ) -> None:
        bin_dir = stub_gh_ci(tmp_path, pr=None, check_runs=None, statuses=None)
        env = shim_env(bin_dir)
        for path in ("rules/branches/main", "rulesets/1", "branches/main"):
            argv = ["gh", "api", "-X", "GET", f"repos/o/r/{path}"]
            assert _run(argv, env).returncode == 1, path

    def test_stub_gh_issue_create_captures_the_body(self, tmp_path: Path) -> None:
        bin_dir = stub_gh_issue_create(tmp_path)
        env = shim_env(bin_dir)

        ok = _run(["gh", "issue", "create", "--title", "t", "--body", "B"], env)
        assert ok.returncode == 0
        assert (tmp_path / "created-body.txt").read_text() == "B"
        assert _run(["gh", "issue", "create"], env).returncode == 2
        assert _run(["gh", "pr", "list"], env).returncode == 2

    @pytest.mark.parametrize(("other_calls", "rc"), [("reject", 2), ("log", 0)])
    def test_stub_gh_issue_list_filters_and_handles_other_calls(
        self, tmp_path: Path, other_calls: str, rc: int
    ) -> None:
        issues = [
            {"number": 1, "author": {"login": "app/github-actions"}},
            {"number": 2, "author": {"login": "human"}},
        ]
        bin_dir = stub_gh_issue_list(
            tmp_path, list_json=json.dumps(issues), other_calls=other_calls
        )
        env = shim_env(bin_dir)
        argv = ["gh", "issue", "list", "--app", "github-actions"]

        listed = _run([*argv, "--jq", ".[].number"], env)
        assert listed.stdout.split() == ["1"]
        assert _run(argv, env).returncode == 2
        assert _run(["gh", "issue", "close", "1"], env).returncode == rc

    def test_stub_gh_issue_list_rejects_an_unknown_mode(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="other_calls"):
            stub_gh_issue_list(tmp_path, list_json="[]", other_calls="maybe")

    def test_stub_gh_issue_list_honours_the_author(self, tmp_path: Path) -> None:
        issues = [{"number": 7, "author": {"login": "bot"}}]
        bin_dir = stub_gh_issue_list(
            tmp_path, list_json=json.dumps(issues), author="bot"
        )

        listed = _run(
            ["gh", "issue", "list", "--app", "github-actions", "--jq", ".[].number"],
            shim_env(bin_dir),
        )

        assert listed.stdout.split() == ["7"]

    def test_stub_gh_records_its_calls(self, tmp_path: Path) -> None:
        bin_dir = stub_gh(tmp_path, exit_code=3, stdout="out\n")
        env = shim_env(bin_dir)

        result = _run(["gh", "pr", "view", "a b"], env)
        _run(["gh", "issue", "list"], env)

        assert (result.returncode, result.stdout) == (3, "out\n")
        assert gh_calls(bin_dir) == [["pr", "view", "a b"], ["issue", "list"]]

    def test_stub_gh_issue_create_records_its_calls(self, tmp_path: Path) -> None:
        bin_dir = stub_gh_issue_create(tmp_path)
        env = shim_env(bin_dir)
        create = ["gh", "issue", "create", "--title", "t u", "--body", "B"]

        assert _run(create, env).returncode == 0
        assert _run(["gh", "pr", "list"], env).returncode == 2

        assert gh_calls(bin_dir) == [create[1:], ["pr", "list"]]

    @pytest.mark.parametrize("other_calls", ["reject", "log"])
    def test_stub_gh_issue_list_records_its_calls(
        self, tmp_path: Path, other_calls: str
    ) -> None:
        bin_dir = stub_gh_issue_list(tmp_path, list_json="[]", other_calls=other_calls)
        env = shim_env(bin_dir)
        listing = ["gh", "issue", "list", "--app", "github-actions", "--jq", ".[]"]
        other = ["gh", "issue", "close", "1"]

        _run(listing, env)
        _run(other, env)

        assert gh_calls(bin_dir) == [listing[1:], other[1:]]

    def test_every_shell_shim_writer_records_its_calls(self) -> None:
        """A new stub cannot skip recording without failing here.

        Each function that writes a shim through ``write_bin_stub`` (the helper
        itself and ``path_with_stub``, which writes a caller-supplied body,
        excepted) must build its script from the shared recording lines.
        """
        source = (_TESTS_DIR / "_tool_fakes.py").read_text(encoding="utf-8")
        recorders = {"_RECORD_ARGV_LINES", "_recording_prelude"}
        generic = {"write_bin_stub", "path_with_stub"}
        writers: dict[str, bool] = {}
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.FunctionDef) or node.name in generic:
                continue
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            if "write_bin_stub" in names:
                writers[node.name] = bool(recorders & names)

        assert {
            "stub_gh",
            "stub_gh_recording",
            "stub_gh_arm",
            "stub_gh_ci",
            "stub_gh_issue_create",
            "stub_gh_issue_list",
            "stub_gh_api",
            "stub_gh_api_routes",
            "__init__",
        } <= set(writers)
        assert [name for name, records in writers.items() if not records] == []


class TestRecordingShim:
    def test_records_argv_and_honours_scripted_exits(self, tmp_path: Path) -> None:
        shim = RecordingShim(
            tmp_path,
            "tool",
            responses={
                "run": GhReply(stdout="run\n"),
                "run --help": GhReply(returncode=5, stdout="help\n", stderr="e"),
            },
            default=GhReply(returncode=9),
        )
        env = shim.env()

        helped = _run(["tool", "run", "--help"], env)
        assert (helped.returncode, helped.stdout, helped.stderr) == (5, "help\n", "e")
        assert _run(["tool", "run", "x"], env).stdout == "run\n"
        assert _run(["tool", "other"], env).returncode == 9
        assert shim.calls == [["run", "--help"], ["run", "x"], ["other"]]

    def test_resolves_through_a_path_under_tmp_path(self, tmp_path: Path) -> None:
        shim = RecordingShim(tmp_path, "tool")
        resolved = _run(["sh", "-c", "command -v tool"], shim.env())

        assert Path(resolved.stdout.strip()) == shim.path
        assert shim.path.is_relative_to(tmp_path)

    def test_env_keeps_a_base_mapping(self, tmp_path: Path) -> None:
        shim = RecordingShim(tmp_path, "tool")

        env = shim.env({"KEEP": "1", "PATH": "/nope"}, EXTRA="2")

        assert env["KEEP"] == "1"
        assert env["EXTRA"] == "2"
        assert env["PATH"].startswith(str(shim.bin_dir))

    def test_rejects_a_key_with_shell_metacharacters(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="metacharacter"):
            RecordingShim(tmp_path, "tool", responses={'a"b': GhReply()})

    def test_claude_shim_answers_its_one_shot_calls(self, tmp_path: Path) -> None:
        shim = fake_claude_cli(tmp_path, agents_json='[{"id": "a1"}]')
        env = shim.env()

        assert json.loads(_run(["claude", "agents", "--json"], env).stdout) == [
            {"id": "a1"}
        ]
        assert "Claude Code" in _run(["claude", "--version"], env).stdout
        for verb in ("stop", "attach", "respawn"):
            assert _run(["claude", verb, "a1"], env).returncode == 0
        assert shim.calls[0] == ["agents", "--json"]

    def test_opencode_shim_answers_help_and_streams_events(
        self, tmp_path: Path
    ) -> None:
        shim = fake_opencode_cli(
            tmp_path, help_text="--pure --dir\n", events=['{"type": "done"}']
        )
        env = shim.env()

        opencode = str(shim.path)
        assert _run([opencode, "run", "--help"], env).stdout == "--pure --dir\n"
        streamed = _run([opencode, "run", "--format", "json", "hi"], env)
        assert streamed.stdout == '{"type": "done"}\n'
        assert shim.calls[-1] == ["run", "--format", "json", "hi"]

    def test_uv_and_pre_commit_shims_record(self, tmp_path: Path) -> None:
        uv = fake_uv_cli(tmp_path)
        hooks = fake_pre_commit_cli(tmp_path, default=GhReply(returncode=1))

        assert _run(["uv", "lock", "--check"], uv.env()).returncode == 0
        assert _run(["pre-commit", "run"], hooks.env()).returncode == 1
        assert uv.calls == [["lock", "--check"]]
        assert hooks.calls == [["run"]]

    def test_uv_shim_replies_per_argv_prefix(self, tmp_path: Path) -> None:
        uv = fake_uv_cli(
            tmp_path,
            responses={"run mypy --no-pretty": GhReply(returncode=1, stdout="bad\n")},
        )

        gate = _run(["uv", "run", "mypy", "--no-pretty", "a.py"], uv.env())
        repo = _run(["uv", "run", "mypy", "src/"], uv.env())

        assert (gate.returncode, gate.stdout) == (1, "bad\n")
        assert repo.returncode == 0
        assert uv.calls == [
            ["run", "mypy", "--no-pretty", "a.py"],
            ["run", "mypy", "src/"],
        ]

    def test_uv_by_cwd_replies_by_working_directory(self, tmp_path: Path) -> None:
        bin_dir = stub_uv_by_cwd(
            tmp_path,
            in_gate_worktree=GhReply(returncode=3, stdout="gate\n", stderr="e"),
            touch_in_gate_worktree="made.txt",
        )
        gate_wt = tmp_path / "root" / "cw-gate-wt-impl-abc"
        gate_wt.mkdir(parents=True)
        env = shim_env(bin_dir)

        inside = subprocess.run(
            ["uv", "run", "x"],
            env=env,
            cwd=gate_wt,
            capture_output=True,
            text=True,
            check=False,
        )
        outside = subprocess.run(
            ["uv", "run", "y"],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

        assert (inside.returncode, inside.stdout, inside.stderr) == (3, "gate\n", "e")
        assert (gate_wt / "made.txt").is_file()
        assert (outside.returncode, outside.stdout) == (0, "")
        assert not (tmp_path / "made.txt").exists()
        assert read_calls(bin_dir, "uv.calls") == [["run", "x"], ["run", "y"]]


class TestInProcessGhFakes:
    def test_fake_gh_records_the_sprint_surface(self) -> None:
        gh = FakeGh(existing={"a": 5}, milestone_exists=True)

        assert gh.find_milestone("M") == (1, True)
        assert gh.milestone_issue_titles(1) == ({"a": 5}, True)
        number = gh.create_issue("b", "body", labels=["x"], milestone=1).number
        assert gh.update_issue_body(number or 0, "new") is True
        assert gh.calls == [
            "find_milestone:M",
            "milestone_issue_titles:1",
            "create_issue:b",
            "update_issue_body:100",
        ]
        assert gh.bodies[100] == "new"

    def test_fake_gh_satisfies_the_gh_surface_at_runtime(self) -> None:
        assert isinstance(FakeGh(), GhSurface)
        assert isinstance(GhClient(), GhSurface)

    def test_fake_gh_close_sweep_calls(self) -> None:
        gh = FakeGh()
        gh.open_issues[7] = "body"
        gh.pr_states["https://github.com/o/r/pull/1"] = "CLOSED"
        gh.fail_issue_state = {"9"}
        gh.fail_close = [GhFailure.AUTH]

        assert gh.fetch_pr_state("https://github.com/o/r/pull/1", timeout=3) == (
            "CLOSED"
        )
        assert gh.fetch_pr_state("https://github.com/o/r/pull/2") is None
        assert gh.fetch_issue_state("7") == "OPEN"
        assert gh.fetch_issue_state("9") is None
        assert gh.close_issue(7, "c", reason="not planned") is GhFailure.AUTH
        assert gh.closed == []
        assert 7 in gh.open_issues
        assert gh.close_issue(7, "c", reason="not planned", timeout=5) is None
        assert gh.closed == [(7, "c", "not planned")]
        assert 7 not in gh.open_issues
        assert gh.fetch_issue_state("7") == "CLOSED"
        assert gh.timeouts[0] == ("fetch_pr_state", 3)
        assert gh.timeouts[-2] == ("close_issue", 5)
        assert all(snapshot == () for snapshot in gh.lock_snapshots)

    def test_post_comment_fake_threads_posts(self) -> None:
        gh = FakePostCommentGh("https://x/issues/1#c-")

        posted = gh.post("1", "hello", cwd=None)

        assert posted is not None
        assert posted.stdout == b"https://x/issues/1#c-1\n"
        assert gh.fetch("1", 5, cwd=None)[0]["url"] == "https://x/issues/1#c-1"
        assert gh.fetch_visibility(timeout=1, cwd=None) == "PUBLIC"
        assert gh.visibility_calls == 1

    def test_ready_gh_scripts_gh_and_delegates_the_rest(self, tmp_path: Path) -> None:
        delegated: list[list[str]] = []

        def _real(
            cmd: list[str], check: bool, capture: bool, *, cwd: Path | None
        ) -> subprocess.CompletedProcess[str]:
            delegated.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        gh = ReadyGh([True, None], ready_rc=1, ready_stderr="no", real_run=_real)

        assert json.loads(gh(["gh", "pr", "view"]).stdout) == {"isDraft": True}
        assert gh(["gh", "pr", "ready"], cwd=tmp_path).returncode == 1
        assert gh(["gh", "pr", "view"]).stderr == "HTTP 502"
        assert gh(["git", "status"]).stdout == "ok"
        assert delegated == [["git", "status"]]
        assert gh.cwds == [None, tmp_path, None]

    def test_ready_gh_defaults_to_the_scripts_real_run(self) -> None:
        gh = ReadyGh([])

        result = gh([sys.executable, "-c", "print('real')"])

        assert result.stdout.strip() == "real"

    def test_gh_comment_records_argv_and_stdin(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cw.gh

        fake = FakeGhComment().install(monkeypatch)

        cw.gh._sp.run(["gh", "issue", "comment"], input=b"body")
        cw.gh._sp.run(["gh", "issue", "comment"])

        assert fake.calls == [["gh", "issue", "comment"]] * 2
        assert fake.bodies == ["body", ""]

    def test_gh_cli_scripts_by_longest_prefix_and_passes_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = (
            FakeGhCli()
            .reply("pr", stdout="any")
            .reply("pr", "view", stdout="view", returncode=0)
            .install(monkeypatch)
        )

        text = subprocess.run(["gh", "pr", "view"], text=True, check=False)
        raw = subprocess.run(["gh", "pr", "list"], check=False)
        unscripted = subprocess.run(["gh", "api"], text=True, check=False)
        passthrough = subprocess.run(
            [sys.executable, "-c", "print(1)"], capture_output=True, check=False
        )

        assert text.stdout == "view"
        assert raw.stdout == b"any"
        assert unscripted.returncode == 1
        assert passthrough.stdout.strip() == b"1"
        assert fake.calls == [["gh", "pr", "view"], ["gh", "pr", "list"], ["gh", "api"]]


class TestSuiteDefaults:
    """The ``subprocess.run`` defaults conftest installs for every unit test."""

    def test_unmocked_gh_answers_as_unauthenticated(self) -> None:
        result = subprocess.run(
            ["gh", "pr", "list"], capture_output=True, text=True, check=False
        )

        assert result.returncode == GH_UNAUTHENTICATED.returncode
        assert "gh auth login" in result.stderr

    def test_a_gh_stub_in_the_test_root_still_runs(self, tmp_path: Path) -> None:
        bin_dir = stub_gh(tmp_path, exit_code=0, stdout="from-stub\n")

        result = _run(["gh", "pr", "list"], shim_env(bin_dir))

        assert result.stdout == "from-stub\n"

    @pytest.mark.parametrize("tool", ["claude", "codex", "opencode"])
    def test_ci_absent_tools_raise_enoent(self, tool: str) -> None:
        with pytest.raises(FileNotFoundError) as excinfo:
            subprocess.run([tool, "--version"], check=False)

        assert excinfo.value.filename == tool

    def test_absent_tool_stub_in_the_root_runs(self, tmp_path: Path) -> None:
        shim = fake_claude_cli(tmp_path)

        assert _run(["claude", "--version"], shim.env()).returncode == 0

    def test_absent_tool_cli_chains_to_the_previous_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[object] = []

        def _previous(
            argv: list[str] | str, *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(subprocess, "run", _previous)
        fake = AbsentToolCli({"alpha"}).install(monkeypatch)

        subprocess.run(["beta"], check=False)
        subprocess.run("alpha", check=False)
        with pytest.raises(FileNotFoundError):
            subprocess.run(["alpha", "x"], check=False)

        assert seen == [["beta"], "alpha"]
        assert fake.calls == [["alpha", "x"]]

    def test_restore_real_run_undoes_the_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        restore_real_run(monkeypatch)

        assert subprocess.run is _tool_fakes._REAL_RUN


class TestReExports:
    def test_fake_gh_head_is_the_lazily_reexported_original(self) -> None:
        assert _tool_fakes.FakeGhHead is _changelog_repair_helpers.FakeGhHead

    def test_unknown_attribute_still_raises(self) -> None:
        with pytest.raises(AttributeError, match="no attribute"):
            _tool_fakes.__getattr__("NoSuchFake")

    def test_runner_and_daemon_fakes_are_the_src_classes(self) -> None:
        core = cw.executor.core
        assert _tool_fakes.FakeFireAndForgetRunner is core.FakeFireAndForgetRunner
        native = cw.native_daemon
        assert _tool_fakes.FakeNativeDaemonClient is native.FakeNativeDaemonClient

    def test_module_imports_without_tests_conftest(self) -> None:
        probe = "import sys, tests._tool_fakes; print('tests.conftest' in sys.modules)"
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )

        assert result.stdout.strip() == "False"

    def test_codex_job_runner_fixture_swaps_the_launcher(
        self, fake_codex_job_runner: cw.executor.core.FakeFireAndForgetRunner
    ) -> None:
        launcher = vars(cw.executor.codex)["RealCodexJobRunner"]

        assert launcher() is fake_codex_job_runner


def _defined_shared_names(path: Path) -> list[tuple[str, int]]:
    source = path.read_text(encoding="utf-8")
    if not mentions_identifier(source, *_SHARED_NAMES):
        return []
    tree = ast.parse(source, filename=str(path))
    found: list[tuple[str, int]] = []
    # Module level only: a method that happens to share a name (a fixture
    # object's ``gh_calls()`` reader) is not a private copy of the helper.
    for node in tree.body:
        if not isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            continue
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            continue
        if node.name in _SHARED_NAMES:
            found.append((node.name, node.lineno))
    return found


class TestNoPrivateDuplicate:
    def test_shared_fakes_are_defined_only_in_the_shared_module(self) -> None:
        strays = [
            f"{path.relative_to(_REPO_ROOT)}:{line} defines {name}"
            for path in sorted(_TESTS_DIR.rglob("*.py"))
            if path.relative_to(_REPO_ROOT).as_posix() != _HOME
            for name, line in _defined_shared_names(path)
        ]

        assert not strays, "use tests/_tool_fakes.py instead:\n" + "\n".join(strays)

    def test_the_shared_module_defines_the_public_names(self) -> None:
        defined = {name for name, _line in _defined_shared_names(_REPO_ROOT / _HOME)}

        assert {
            "FakeGh",
            "ReadyGh",
            "ScriptedCodexRunner",
            "write_bin_stub",
            "stub_gh_arm",
            "stub_gh_ci",
            "path_with_stub",
            "prepend_to_path",
            "marked_parts",
            "tracker_io_refresh_result",
            "tracker_io_turn_result",
            "codex_usage_stdout",
            "finalize_document",
            "finalize_turn_result",
            "finalize_describe_reply",
            "FinalizeGhCli",
            "stub_prep_pr_finalize",
            "stub_cw_cli",
        } <= defined

    def test_test_classes_are_skipped(self, tmp_path: Path) -> None:
        probe = tmp_path / "probe.py"
        probe.write_text(
            "class TestGhChecks:\n    pass\n\n"
            "class FakeGh:\n    def gh_calls(self):\n        pass\n"
        )

        assert _defined_shared_names(probe) == [("FakeGh", 4)]


class TestPathStubHelpers:
    """``path_with_stub`` / ``prepend_to_path`` put a stub dir first on ``PATH``.

    Each test owns its ``MonkeyPatch`` and undoes it explicitly, so the helper's
    own restore behaviour is observable without a pytester dependency.
    """

    def test_path_with_stub_prepends_an_executable_stub_dir(
        self, tmp_path: Path
    ) -> None:
        original = os.environ["PATH"]
        mp = pytest.MonkeyPatch()
        try:
            bin_dir = path_with_stub(mp, tmp_path, "tool", "#!/bin/sh\necho hi\n")

            assert bin_dir == tmp_path / "bin"
            assert os.access(bin_dir / "tool", os.X_OK)
            assert (bin_dir / "tool").read_text() == "#!/bin/sh\necho hi\n"
            head, sep, rest = os.environ["PATH"].partition(os.pathsep)
            assert head == str(bin_dir)
            assert sep == os.pathsep
            assert rest == original
        finally:
            mp.undo()

    def test_undo_restores_the_original_path(self, tmp_path: Path) -> None:
        original = os.environ["PATH"]
        mp = pytest.MonkeyPatch()
        path_with_stub(mp, tmp_path, "tool", "#!/bin/sh\n")
        assert os.environ["PATH"] != original

        mp.undo()

        assert os.environ["PATH"] == original

    def test_base_outside_tmp_path_is_honoured(self, tmp_path: Path) -> None:
        mp = pytest.MonkeyPatch()
        try:
            with tempfile.TemporaryDirectory() as raw:
                bin_dir = path_with_stub(mp, Path(raw), "tool", "#!/bin/sh\n")

                assert bin_dir == Path(raw) / "bin"
                assert not (tmp_path / "bin").exists()
        finally:
            mp.undo()

    def test_keep_existing_false_replaces_path(self, tmp_path: Path) -> None:
        mp = pytest.MonkeyPatch()
        try:
            bin_dir = path_with_stub(
                mp, tmp_path, "tool", "#!/bin/sh\n", keep_existing=False
            )

            assert os.environ["PATH"] == str(bin_dir)
        finally:
            mp.undo()

    def test_the_stub_runs_by_bare_name(self, tmp_path: Path) -> None:
        mp = pytest.MonkeyPatch()
        try:
            path_with_stub(mp, tmp_path, "tool", "#!/bin/sh\necho hi\n")

            result = subprocess.run(
                ["tool"], capture_output=True, text=True, check=False
            )

            assert result.stdout == "hi\n"
        finally:
            mp.undo()

    def test_prepend_to_path_uses_an_existing_dir_and_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        original = os.environ["PATH"]
        existing = tmp_path / "host-bin"
        existing.mkdir()
        mp = pytest.MonkeyPatch()
        try:
            returned = prepend_to_path(mp, existing)

            assert returned == existing
            assert os.environ["PATH"] == f"{existing}{os.pathsep}{original}"
            assert list(existing.iterdir()) == []
            assert not (tmp_path / "bin").exists()
        finally:
            mp.undo()

    def test_prepend_to_path_keep_existing_false_replaces_path(
        self, tmp_path: Path
    ) -> None:
        mp = pytest.MonkeyPatch()
        try:
            prepend_to_path(mp, tmp_path, keep_existing=False)

            assert os.environ["PATH"] == str(tmp_path)
        finally:
            mp.undo()

    def test_two_stubs_in_one_base_share_one_bin_dir(self, tmp_path: Path) -> None:
        mp = pytest.MonkeyPatch()
        try:
            first = path_with_stub(mp, tmp_path, "one", "#!/bin/sh\n")
            second = path_with_stub(mp, tmp_path, "two", "#!/bin/sh\n")

            assert first == second == tmp_path / "bin"
            assert (first / "one").exists()
            assert (first / "two").exists()
        finally:
            mp.undo()


def _is_path_setenv(node: ast.AST) -> ast.Call | None:
    """*node* when it is a ``<x>.setenv("PATH", <value>)`` call, else ``None``."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "setenv"):
        return None
    if len(node.args) < 2:
        return None
    key = node.args[0]
    if isinstance(key, ast.Constant) and key.value == "PATH":
        return node
    return None


def _reads_process_env(node: ast.AST) -> bool:
    """Whether *node*'s subtree reads ``os.environ`` or calls ``os.getenv``."""
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Attribute)
            and isinstance(child.value, ast.Name)
            and child.value.id == "os"
            and child.attr in {"environ", "getenv"}
        ):
            return True
    return False


def _open_coded_path_prepends(source: str, filename: str) -> list[int]:
    """Line numbers of ``setenv("PATH", ...)`` calls that read the current PATH."""
    if not mentions_identifier(source, "setenv"):
        return []
    tree = ast.parse(source, filename=filename)
    lines: list[int] = []
    for node in ast.walk(tree):
        call = _is_path_setenv(node)
        if call is not None and _reads_process_env(call.args[1]):
            lines.append(call.lineno)
    return sorted(lines)


class TestNoOpenCodedPathPrepend:
    """Only the ``monkeypatch.setenv("PATH", ...)`` prepend family is guarded.

    Child-env dicts (``env={"PATH": ...}``), ``setitem`` and replace-PATH calls
    that read no current ``PATH`` are a different idiom and stay out of scope.
    """

    def test_no_test_module_open_codes_a_path_prepend(self) -> None:
        strays = [
            f"{path.relative_to(_REPO_ROOT)}:{line}"
            for path in sorted(_TESTS_DIR.rglob("*.py"))
            if path.relative_to(_REPO_ROOT).as_posix() != _HOME
            for line in _open_coded_path_prepends(
                path.read_text(encoding="utf-8"), str(path)
            )
        ]

        assert not strays, (
            "use tests/_tool_fakes.py::path_with_stub / prepend_to_path:\n"
            + "\n".join(strays)
        )

    def test_the_scan_sees_each_form(self) -> None:
        positives = (
            'monkeypatch.setenv("PATH", f"{d}{os.pathsep}{os.environ[\'PATH\']}")',
            'monkeypatch.setenv("PATH", f"{d}:" + os.environ.get("PATH", ""))',
            'monkeypatch.setenv("PATH", str(d) + os.pathsep + os.getenv("PATH", ""))',
        )
        negatives = (
            'monkeypatch.setenv("PATH", str(empty))',
            'monkeypatch.setenv("PATH", "")',
            'monkeypatch.setenv("PATH", child_path)',
            "env[\"PATH\"] = f\"{x}:{env.get('PATH', '')}\"",
            'monkeypatch.setenv("HOME", os.environ["PATH"])',
            'monkeypatch.setenv("PATH")',
        )

        for source in positives:
            assert _open_coded_path_prepends(source, "<probe>") == [1], source
        for source in negatives:
            assert _open_coded_path_prepends(source, "<probe>") == [], source


class TestScriptedCodexRunner:
    """The shared argv/stdin-aware ``CodexRunner`` double."""

    _WORKTREE = Path("/unused")
    _ARGV = ("codex", "exec", "--output-schema", "s.json", "-o", "o.json")

    def _run(
        self, runner: ScriptedCodexRunner, stdin: str | None = "prompt"
    ) -> CodexRunResult:
        return runner.run(self._WORKTREE, list(self._ARGV), 30, stdin=stdin)

    def test_first_matching_rule_answers_and_the_call_is_recorded(self) -> None:
        runner = ScriptedCodexRunner()
        runner.add(stdin_contains("alpha"), CodexRunResult(1, "", "alpha-rule"))
        runner.add(any_call, CodexRunResult(0, "", "", output_file_content="{}"))

        assert self._run(runner, "alpha beta").stderr == "alpha-rule"
        assert self._run(runner, "beta").output_file_content == "{}"
        assert [call["stdin"] for call in runner.calls] == ["alpha beta", "beta"]
        assert runner.calls[0]["argv"] == list(self._ARGV)
        assert runner.calls[0]["timeout"] == 30
        assert runner.calls[0]["cwd"] == self._WORKTREE

    def test_stdin_contains_needs_every_fragment_and_a_stdin(self) -> None:
        match = stdin_contains("a", "b")

        assert match([], "a b")
        assert not match([], "a")
        assert not match([], None)

    def test_times_spends_a_rule_then_falls_through(self) -> None:
        runner = ScriptedCodexRunner()
        runner.add(any_call, CodexRunResult(0, "once", ""), times=1)
        runner.add(any_call, CodexRunResult(0, "after", ""))

        assert [self._run(runner).stdout for _ in range(3)] == [
            "once",
            "after",
            "after",
        ]

    def test_a_callable_reply_sees_the_call(self) -> None:
        runner = ScriptedCodexRunner()
        runner.add(
            any_call,
            lambda argv, stdin: CodexRunResult(0, f"{argv[-1]}|{stdin}", ""),
        )

        assert self._run(runner).stdout == "o.json|prompt"

    def test_timed_out_nonzero_and_empty_output_replies_pass_through(self) -> None:
        runner = ScriptedCodexRunner()
        runner.add(stdin_contains("t"), CodexRunResult(-1, "", "", timed_out=True))
        runner.add(stdin_contains("n"), CodexRunResult(2, "", "boom"))
        runner.add(any_call, CodexRunResult(0, "", "", output_file_content=""))

        assert self._run(runner, "t").timed_out is True
        assert self._run(runner, "n").returncode == 2
        assert self._run(runner, "e").output_file_content == ""

    def test_an_unmatched_call_raises(self) -> None:
        runner = ScriptedCodexRunner()

        with pytest.raises(AssertionError, match="no rule answers"):
            self._run(runner)


class TestFinalizeFakes:
    """The codex FINALIZE executor's shared fakes (#3062)."""

    _FIELDS = ("posted_comment_ids", "post_failure_reason", "status", "blocker")

    def test_finalize_document_is_the_strict_four_field_report(self) -> None:
        doc = json.loads(finalize_document())

        assert tuple(doc) == self._FIELDS
        assert doc["posted_comment_ids"] == [FINALIZE_COMMENT_ID]
        assert FinalizeTurnDocument.model_validate_json(finalize_document())

    def test_finalize_document_overrides_replace_and_extend(self) -> None:
        doc = json.loads(finalize_document(status="blocked", extra="x"))

        assert doc["status"] == "blocked"
        assert doc["extra"] == "x"

    def test_finalize_turn_result_defaults_to_the_default_document(self) -> None:
        result = finalize_turn_result()

        assert result.returncode == 0
        assert result.output_file_content == finalize_document()

    def test_finalize_turn_result_carries_an_explicit_document_and_failure(
        self,
    ) -> None:
        result = finalize_turn_result("{}", returncode=2, stderr="boom")

        assert (result.returncode, result.stderr) == (2, "boom")
        assert result.output_file_content == "{}"

    def test_finalize_describe_reply_writes_only_the_given_files(
        self, tmp_path: Path
    ) -> None:
        reply = finalize_describe_reply(title="t", body=None, override="o")

        result = reply.play(tmp_path)

        assert result.output_file_content == finalize_document()
        written = {p.name: p.read_text() for p in (tmp_path / ".cw").iterdir()}
        assert written == {"finalize-pr-title.txt": "t", "finalize-override.md": "o"}

    def test_finalize_gh_reads_back_the_body_cw_wrote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gh = FinalizeGhCli(body="first", head="h")
        gh.install(monkeypatch)
        body = tmp_path / "b.md"

        def _read() -> object:
            done = subprocess.run(
                ["gh", "pr", "view", "u", "--json", "body,headRefOid"],
                capture_output=True,
                text=True,
                check=False,
            )
            return json.loads(done.stdout)["body"]

        def _write(verb: str, text: str) -> None:
            body.write_text(text, encoding="utf-8")
            subprocess.run(["gh", "pr", verb, "--body-file", str(body)], check=False)

        assert _read() == "first"
        gh.reply("pr", "create").reply("pr", "edit", returncode=1)
        _write("create", "created")
        _write("edit", "refused")
        assert _read() == "created"
        gh.reply("pr", "edit")
        _write("edit", "edited")
        assert _read() == "edited"
        gh.reply("pr", "view", "u", stdout='{"body": "scripted"}')
        assert _read() == "scripted"

    def test_stub_prep_pr_finalize_exits_scripted_codes_and_logs_calls(
        self, tmp_path: Path
    ) -> None:
        stub = stub_prep_pr_finalize(
            tmp_path,
            check_exit=1,
            check_stderr="no",
            arm_exit=3,
            arm_stdout='{"status": "x"}',
            arm_stderr="warn",
        )
        assert isinstance(stub, ScriptStub)
        assert stub.script == tmp_path / ".claude" / "scripts" / "prep_pr_finalize.py"
        assert stub.calls() == []

        check = _run([sys.executable, str(stub.script), "check-automerge-allowed"], {})
        arm = _run([sys.executable, str(stub.script), "arm-automerge", "7", "a b"], {})
        other = _run([sys.executable, str(stub.script), "bogus"], {})

        assert (check.returncode, check.stderr) == (1, "no")
        assert (arm.returncode, arm.stdout, arm.stderr) == (
            3,
            '{"status": "x"}',
            "warn",
        )
        assert other.returncode == 2
        assert stub.calls() == [
            ["check-automerge-allowed"],
            ["arm-automerge", "7", "a b"],
            ["bogus"],
        ]

    def test_stub_prep_pr_finalize_answers_ci_hold_and_carries_the_literal(
        self, tmp_path: Path
    ) -> None:
        stub = stub_prep_pr_finalize(tmp_path)
        # The codex release probe skips a script whose text lacks this word.
        assert "ci-hold" in stub.script.read_text(encoding="utf-8")
        script = [sys.executable, str(stub.script)]

        status = _run([*script, "ci-hold", "status", "--json"], {})
        release = _run([*script, "ci-hold", "release", "--repo-path", "/w"], {})
        hold = _run([*script, "ci-hold", "set", "--base", "main"], {})

        assert [r.returncode for r in (status, release, hold)] == [0, 0, 0]
        assert json.loads(status.stdout)["state"] == "none"
        assert json.loads(release.stdout) == {"hold": "released", "was": "none"}
        assert json.loads(hold.stdout)["hold"] == "set"
        assert stub.calls() == [
            ["ci-hold", "status", "--json"],
            ["ci-hold", "release", "--repo-path", "/w"],
            ["ci-hold", "set", "--base", "main"],
        ]

    def test_stub_prep_pr_finalize_runs_by_path_and_logs_its_argv(
        self, tmp_path: Path
    ) -> None:
        stub = stub_prep_pr_finalize(tmp_path, arm_stdout='{"status": "armed"}')

        assert stub.script.read_text(encoding="utf-8").startswith(
            f"#!{sys.executable}\n"
        )
        assert os.access(stub.script, os.X_OK)

        done = _run([str(stub.script), "arm-automerge", "7", "--flag", "a b"], {})

        assert (done.returncode, done.stdout) == (0, '{"status": "armed"}')
        assert stub.calls() == [["arm-automerge", "7", "--flag", "a b"]]

    def test_stub_prep_pr_finalize_honours_hold_exit_and_stderr(
        self, tmp_path: Path
    ) -> None:
        stub = stub_prep_pr_finalize(tmp_path, hold_exit=1, hold_stderr="cannot")
        script = [sys.executable, str(stub.script)]

        for action in ("set", "status", "release"):
            done = _run([*script, "ci-hold", action], {})
            assert (done.returncode, done.stdout, done.stderr) == (1, "", "cannot")

        assert len(stub.calls()) == 3

    def test_stub_prep_pr_finalize_unknown_ci_hold_action_exits_2(
        self, tmp_path: Path
    ) -> None:
        stub = stub_prep_pr_finalize(tmp_path)
        script = [sys.executable, str(stub.script)]

        assert _run([*script, "ci-hold", "bogus"], {}).returncode == 2
        assert _run([*script, "ci-hold"], {}).returncode == 2
        assert stub.calls() == [["ci-hold", "bogus"], ["ci-hold"]]

    def test_stub_prep_pr_finalize_builds_the_gh_stderr_object(
        self, tmp_path: Path
    ) -> None:
        stub = stub_prep_pr_finalize(tmp_path, arm_exit=1, arm_gh_stderr="refused")

        done = _run([sys.executable, str(stub.script), "arm-automerge"], {})

        assert done.returncode == 1
        assert json.loads(done.stdout)["gh_stderr"] == "refused"

    def test_a_callable_cw_reply_sees_the_args(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = stub_cw_cli(
            monkeypatch,
            {
                "review a": lambda args: GhReply(0, "|".join(args)),
                "review b": [lambda _args: None, GhReply(1)],
            },
        )

        first = gates_module.run_cw_cli(tmp_path, ["review", "a", "x"])
        gone = gates_module.run_cw_cli(tmp_path, ["review", "b"])
        then = gates_module.run_cw_cli(tmp_path, ["review", "b"])

        assert first is not None
        assert first.stdout == "review|a|x"
        assert gone is None
        assert then is not None
        assert then.returncode == 1
        assert len(fake.calls) == 3

    def test_signoff_render_echo_mirrors_the_unchanged_exit(
        self, tmp_path: Path
    ) -> None:
        body = tmp_path / "body.md"
        current = tmp_path / "current.md"
        args = ["--body-file", str(body), "--current-body-file", str(current)]
        body.write_text("same\r\n\n", encoding="utf-8")
        current.write_text("same\n", encoding="utf-8")

        assert signoff_render_echo(args) == GhReply(3, "", "")

    def test_signoff_render_echo_prints_a_changed_body(self, tmp_path: Path) -> None:
        body = tmp_path / "body.md"
        current = tmp_path / "current.md"
        body.write_text("new\n", encoding="utf-8")
        current.write_text("old\n", encoding="utf-8")
        args = ["--body-file", str(body), "--current-body-file", str(current)]

        assert signoff_render_echo(args) == GhReply(0, "new\n", "")

    def test_stub_cw_cli_answers_by_longest_prefix_and_records_calls(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = stub_cw_cli(
            monkeypatch,
            {
                "review": GhReply(0, "generic"),
                "review check-approval": GhReply(1, "out", "err"),
                "dev-queue adopted-prs": GhReply(0, ""),
            },
        )
        done = gates_module.run_cw_cli(
            tmp_path, ["review", "check-approval", "--tier", "large"]
        )
        generic = gates_module.run_cw_cli(tmp_path, ["review", "other"])
        # The merge gate's own import of run_cw_cli is replaced too.
        adopted = merge_gate_module._adopted_heads(tmp_path, "c")

        assert isinstance(fake, FakeCwCli)
        assert done is not None
        assert (done.returncode, done.stdout, done.stderr) == (1, "out", "err")
        assert generic is not None
        assert generic.stdout == "generic"
        assert adopted == []
        assert fake.calls == [
            ["review", "check-approval", "--tier", "large"],
            ["review", "other"],
            ["dev-queue", "adopted-prs", "-c", "c"],
        ]
        assert fake.cwds == [tmp_path, tmp_path, tmp_path]

    def test_stub_cw_cli_none_is_a_cli_that_could_not_finish(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_cw_cli(monkeypatch, {"dev-queue": None})

        assert gates_module.run_cw_cli(tmp_path, ["dev-queue", "adopted-prs"]) is None

    def test_stub_cw_cli_list_replies_are_consumed_then_the_last_repeats(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_cw_cli(monkeypatch, {"x": [GhReply(0, "one"), GhReply(0, "two")]})

        outs = [
            r.stdout
            for r in (gates_module.run_cw_cli(tmp_path, ["x"]) for _ in range(3))
            if r is not None
        ]

        assert outs == ["one", "two", "two"]

    def test_stub_cw_cli_refuses_an_unscripted_call(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_cw_cli(monkeypatch, {"known": GhReply()})

        with pytest.raises(AssertionError, match="no scripted cw CLI reply"):
            gates_module.run_cw_cli(tmp_path, ["unknown"])


class TestStationFindingsDoc:
    """#3527: the station fake builds mixed-severity documents too."""

    def _severities(self, reply: object) -> list[str]:
        assert isinstance(reply, CodexRunResult)
        assert reply.output_file_content is not None
        doc = json.loads(reply.output_file_content)
        return [finding["severity"] for finding in doc["findings"]]

    def test_no_severity_is_a_clean_document(self) -> None:
        assert self._severities(station_findings_doc("Plan Reviewer")) == []

    def test_severity_and_severities_combine_in_order(self) -> None:
        reply = station_findings_doc(
            "Plan Reviewer", severity="MUST_FIX", severities=("SHOULD_FIX", "NIT")
        )

        assert self._severities(reply) == ["MUST_FIX", "SHOULD_FIX", "NIT"]

    def test_plan_fields_are_merged_into_every_finding(self) -> None:
        """#4246: the Plan Reviewer's own fields reach every finding."""
        reply = station_findings_doc(
            "Plan Reviewer",
            severity="MUST_FIX",
            severities=("SHOULD_FIX",),
            plan_fields={"rule_id": "C1.1", "check": "1"},
        )
        plain = station_findings_doc("Plan Reviewer", severity="MUST_FIX")

        assert reply.output_file_content is not None
        assert plain.output_file_content is not None
        findings = json.loads(reply.output_file_content)["findings"]
        assert [f["rule_id"] for f in findings] == ["C1.1", "C1.1"]
        assert [f["check"] for f in findings] == ["1", "1"]
        (bare,) = json.loads(plain.output_file_content)["findings"]
        assert "rule_id" not in bare


class TestSharedGhFixture:
    """The suite-wide ``gh`` fixture (#3861) installs a ``FakeGhCli``."""

    def test_shared_gh_installs_a_fake_gh_cli(self, gh: FakeGhCli) -> None:
        assert isinstance(gh, FakeGhCli)
        installed: object = subprocess.run
        assert installed is gh

    class TestLocalOverride:
        @pytest.fixture
        def gh(self) -> str:
            return "local"

        def test_a_module_level_gh_fixture_wins(self, gh: str) -> None:
            assert gh == "local"


def test_stub_prep_pr_finalize_refuses_the_first_arms_then_answers(
    tmp_path: Path,
) -> None:
    from tests._tool_fakes import stub_prep_pr_finalize

    first = "changelog_merge_freeze: held"
    second = "pr_conflicting: GitHub reports the PR conflicting"
    stub = stub_prep_pr_finalize(tmp_path, arm_refusals=(first, second))
    replies = []
    for _ in range(3):
        done = subprocess.run(
            [sys.executable, str(stub.script), "arm-automerge", "7"],
            capture_output=True,
            text=True,
            check=False,
        )
        replies.append((done.returncode, done.stdout))

    assert [code for code, _ in replies] == [1, 1, 0]
    assert json.loads(replies[0][1])["gh_stderr"] == first
    assert json.loads(replies[1][1])["gh_stderr"] == second
    assert len(stub.calls()) == 3


class TestStubGhApi:
    def test_records_argv_applies_jq_and_passes_exit_through(
        self, tmp_path: Path
    ) -> None:
        body = '{"workflow_runs":[{"conclusion":"success"}]}'
        fake_bin = _tool_fakes.stub_gh_api(tmp_path, response=body)
        env = shim_env(fake_bin)
        query = ["api", "repos/o/r/actions", "--jq", ".workflow_runs[0].conclusion"]
        result = _run(["gh", *query], env)
        assert (result.returncode, result.stdout.strip()) == (0, "success")

        rejected = _run(["gh", "issue", "list"], env)
        assert rejected.returncode == 2
        assert_gh_calls(fake_bin, [query, ["issue", "list"]])

        failing_dir = tmp_path / "failing"
        failing_dir.mkdir()
        failing_bin = _tool_fakes.stub_gh_api(failing_dir, response="", exit_code=4)
        failed = _run(["gh", "api", "x"], shim_env(failing_bin))
        assert failed.returncode == 4
        assert_gh_calls(failing_bin, [["api", "x"]])


class TestStubGhApiRoutes:
    def test_routes_by_url_applies_jq_and_records_argv(self, tmp_path: Path) -> None:
        fake_bin = _tool_fakes.stub_gh_api_routes(
            tmp_path,
            {
                "/jobs": (0, '{"jobs":[{"id":7}]}'),
                "/runs?a=1&b=2": (0, '{"total_count":2}'),
                "/rerun": (4, '{"ignored":true}'),
            },
        )
        env = shim_env(fake_bin)
        jobs = ["api", "repos/o/r/jobs?per_page=1", "--jq", ".jobs[].id"]
        runs = ["api", "-X", "GET", "repos/o/r/runs?a=1&b=2"]
        rerun = ["api", "-X", "POST", "repos/o/r/rerun"]
        unrouted = ["api", "repos/o/r/other"]
        non_api = ["issue", "list", "/jobs"]

        first = _run(["gh", *jobs], env)
        second = _run(["gh", *runs], env)
        failed = _run(["gh", *rerun], env)
        missed = _run(["gh", *unrouted], env)
        rejected = _run(["gh", *non_api], env)

        assert (first.returncode, first.stdout.strip()) == (0, "7")
        assert (second.returncode, second.stdout) == (0, '{"total_count":2}')
        assert (failed.returncode, failed.stdout) == (4, "")
        assert missed.returncode == 2
        assert rejected.returncode == 2
        assert_gh_calls(fake_bin, [jobs, runs, rerun, unrouted, non_api])
