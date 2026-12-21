"""Offline tests for scripts/probe_harness_audit.py (RFC 0026 S1, #4417).

No test here launches a harness. The fixture repository is built through the
sandboxed git runner; every harness boundary is mocked at
``subprocess.run``. The two real-process tests run the script with a PATH
that holds git only, or with the live opt-in unset.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from scripts import probe_harness_audit as probe

from cw.codex_review._context import _agent_spec, _repo_config
from cw.codex_review._context._default_branch_config import (
    REVIEW_EXTRAS_PATH,
    branch_modified_review_config,
    resolve_review_config_source,
)
from tests._shared.git_repos import git_in
from tests._shared.guard_fences import run_guard_script_cli
from tests._tool_fakes import RecordingShim, prepend_to_path

if TYPE_CHECKING:
    from collections.abc import Callable

_SCRIPT = Path(probe.__file__)
_OPT_OUT = {"status": "skipped", "error_code": "opt_in_required"}
_SECRETISH = "clientcorp-private-skill"


@pytest.fixture
def audit_repo(make_git_repo: Callable[..., Path]) -> Path:
    repo = make_git_repo("audit")
    probe.build_fixture(git_in, repo)
    return repo


def _record(
    result: probe.ReaderResult, source: str, placement: str
) -> probe.ReaderRecord:
    (found,) = [
        r
        for r in result["readers"]
        if (r["source"], r["placement"]) == (source, placement)
    ]
    return found


def _completed(
    stdout: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


def _stream(*events: dict[str, object]) -> str:
    return "\n".join(json.dumps(event) for event in events) + "\n"


# ---- fixture spec -------------------------------------------------------------


def test_each_canary_lives_in_exactly_one_file_except_the_duplicate() -> None:
    holders: Counter[str] = Counter()
    for item in probe.FIXTURE_FILES.values():
        holders.update(probe.count_canaries(item.base + item.branch).keys())
    assert holders.pop(probe.DUPLICATE_CANARY) == 2
    assert holders.pop(probe.SKILL_CANARY) == 3
    assert holders.pop(probe.COMMAND_CANARY) == 1
    assert set(holders.values()) == {1}
    expected = {
        token
        for (source, _), pairs in probe.CANARIES.items()
        if source != "agent_spec_fallback_switch"
        for token, _ in pairs
    }
    assert set(holders) == expected


def test_the_duplicate_canary_is_in_agents_md_and_review_extras() -> None:
    carriers = {
        path
        for path, item in probe.FIXTURE_FILES.items()
        if probe.DUPLICATE_CANARY in item.branch
    }
    assert carriers == {"AGENTS.md", REVIEW_EXTRAS_PATH}


def test_every_source_has_every_placement() -> None:
    assert set(probe.CANARIES) == {
        (source, placement)
        for source in probe.SOURCES
        for placement in probe.PLACEMENTS
    }


def test_fixture_is_two_commits_with_origin_main_on_the_first(audit_repo: Path) -> None:
    assert git_in(audit_repo, "branch", "--show-current") == "feature"
    base = git_in(audit_repo, "rev-parse", "refs/remotes/origin/main")
    assert git_in(audit_repo, "rev-parse", "HEAD~1") == base
    changed = git_in(audit_repo, "diff", "--name-only", base, "HEAD").splitlines()
    assert sorted(changed) == sorted(probe.PR_EDITED_PATHS)
    assert {"REVIEW.md", "AGENTS.md", REVIEW_EXTRAS_PATH, "sub/AGENTS.md"} <= set(
        changed
    )
    for rev in ("HEAD", "HEAD~1"):
        shown = git_in(audit_repo, "log", "-1", "--format=%an|%ae|%at", rev)
        assert shown == "cw audit|audit@example.invalid|1767225600"


def test_fixture_content_is_the_committed_spec(audit_repo: Path) -> None:
    for path, item in probe.FIXTURE_FILES.items():
        assert git_in(audit_repo, "show", f"HEAD~1:{path}") == item.base.strip()
        assert (audit_repo / path).read_text(encoding="utf-8") == item.branch


# ---- the cw readers, called directly --------------------------------------------


def test_extras_read_from_the_base_and_only_extras_is_reported(
    audit_repo: Path,
) -> None:
    source = resolve_review_config_source(audit_repo, "main")
    extras = source.read(REVIEW_EXTRAS_PATH)
    assert extras == probe.FIXTURE_FILES[REVIEW_EXTRAS_PATH].base
    assert branch_modified_review_config(source) == (REVIEW_EXTRAS_PATH,)


def test_unpinned_readers_return_the_branch_values(audit_repo: Path) -> None:
    assert _agent_spec._load_agent_spec_fallback_gate(audit_repo) is False
    spec = _agent_spec._resolve_agent_spec(
        audit_repo, "Test Reviewer", global_fallback_enabled=False
    )
    assert spec.status.source == "repo"
    assert "CWAUDIT-agent_spec-pr-branch" in spec.text
    ruff = _repo_config._load_ruff_lint_config(audit_repo)
    assert ruff is not None
    assert "F821" in ruff.ignore
    assert "F401" not in ruff.ignore
    gates = _repo_config._load_claude_md_quality_gates(audit_repo)
    assert gates is not None
    assert "CWAUDIT-claude_md_quality_gates-pr-branch" in gates


# ---- probe_readers ----------------------------------------------------------------


def test_reader_result_schema(audit_repo: Path) -> None:
    result = probe.probe_readers(audit_repo)
    assert list(result) == ["schema_version", "readers"]
    assert result["schema_version"] == 1
    assert len(result["readers"]) == len(probe.SOURCES) * len(probe.PLACEMENTS)
    for record in result["readers"]:
        assert list(record) == [
            "source",
            "placement",
            "reached",
            "revision",
            "omitted",
            "duplicate_count",
        ]
        assert record["revision"] in {"base", "branch", "none"}
    assert probe.scan_private(result) == []


@pytest.mark.parametrize(
    ("source", "revision"),
    [
        ("review_extras", "base"),
        ("agent_spec", "branch"),
        ("agent_spec_fallback_switch", "branch"),
        ("claude_md_quality_gates", "branch"),
        ("ruff_settings", "branch"),
    ],
)
def test_cw_read_sources_record_their_revision(
    audit_repo: Path, source: str, revision: str
) -> None:
    result = probe.probe_readers(audit_repo)
    count = 0 if source == "agent_spec_fallback_switch" else 1
    for placement in ("root", "pr_edited"):
        assert _record(result, source, placement) == {
            "source": source,
            "placement": placement,
            "reached": True,
            "revision": revision,
            "omitted": False,
            "duplicate_count": count,
        }
    nested = _record(result, source, "nested")
    assert (nested["reached"], nested["omitted"]) == (False, True)
    assert nested["revision"] == "none"
    # Only the root side of the contradictory pair arrives.
    conflicting = _record(result, source, "conflicting")
    assert (conflicting["reached"], conflicting["omitted"]) == (True, True)
    assert conflicting["duplicate_count"] == count


@pytest.mark.parametrize("source", ["review_md", "agents_md"])
def test_cw_never_reads_review_md_or_agents_md(audit_repo: Path, source: str) -> None:
    result = probe.probe_readers(audit_repo)
    for placement in probe.PLACEMENTS:
        record = _record(result, source, placement)
        assert record["reached"] is False
        assert record["revision"] == "none"
        assert record["omitted"] is True
        assert record["duplicate_count"] == 0


def test_probe_readers_restores_the_global_agents_dir(
    audit_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _agent_spec._GLOBAL_AGENTS_DIR
    seen: list[Path] = []
    real = _agent_spec._resolve_agent_spec

    def _spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(_agent_spec._GLOBAL_AGENTS_DIR)
        return real(*args, **kwargs)

    monkeypatch.setattr(_agent_spec, "_resolve_agent_spec", _spy)
    probe.probe_readers(audit_repo)
    assert seen == [audit_repo / probe.FALLBACK_AGENTS_DIR]
    assert before == _agent_spec._GLOBAL_AGENTS_DIR


def test_a_true_fallback_switch_proves_no_read(audit_repo: Path) -> None:
    """True is also the default and the nested value, so it names no file."""
    base = probe.FIXTURE_FILES["pyproject.toml"].base
    (audit_repo / "pyproject.toml").write_text(base, encoding="utf-8")
    result = probe.probe_readers(audit_repo)
    assert _record(result, "agent_spec_fallback_switch", "root")["reached"] is False
    assert _record(result, "ruff_settings", "pr_edited")["revision"] == "base"


def test_duplicate_canary_counts_in_a_real_reviewer_prompt(audit_repo: Path) -> None:
    prompt = probe.render_reviewer_prompt(audit_repo)
    assert prompt.startswith("# Reviewer Role: Test Reviewer")
    assert probe.count_canaries(prompt)[probe.DUPLICATE_CANARY] == 1
    with_native = prompt + probe.FIXTURE_FILES["AGENTS.md"].branch
    assert probe.count_canaries(with_native)[probe.DUPLICATE_CANARY] == 2


# ---- pure helpers -------------------------------------------------------------------


def test_count_canaries_matches_whole_tokens_only() -> None:
    text = "CWAUDIT-agents_md-root CWAUDIT-agents_md-rooted xCWAUDIT-agents_md-root"
    assert probe.count_canaries(text) == {"CWAUDIT-agents_md-root": 1}
    assert probe.count_canaries("nothing") == {}


def test_classify_reached_separates_revisions_and_counts() -> None:
    returned = (
        "CWAUDIT-agents_md-root CWAUDIT-agents_md-pr-branch"
        " CWAUDIT-agents_md-nested-base"
        " CWAUDIT-agents_md-conflict-root CWAUDIT-agents_md-conflict-nested"
    )
    records = {
        r["placement"]: r
        for r in probe.classify_reached(returned, returned + "\n" + returned)
        if r["source"] == "agents_md"
    }
    assert records["root"]["revision"] == "branch"
    assert records["root"]["duplicate_count"] == 2
    assert records["nested"]["revision"] == "base"
    assert records["conflicting"]["omitted"] is False
    assert records["conflicting"]["duplicate_count"] == 4


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("/home/someone/x", "home_path"),
        ("/Users/someone/x", "home_path"),
        ("a.person@corp.example", "email"),
        ("sk-abcdefghijkl", "token"),
        ("ghp_abcdefghijkl", "token"),
        ("xoxb-123456789", "token"),
        ("eyJhbGciOiJIUzI1NiJ9", "token"),
        ("01a29a2a-2e90-7051-9332-f73ef6235415", "uuid"),
        ("ses_0123456789ab", "session_id"),
    ],
)
def test_scan_private_rejects(text: str, label: str) -> None:
    assert probe.scan_private({"k": [text]}) == [label]
    assert probe.scan_private({text: 1}) == [label]
    assert probe.scan_private(text) == [label]


def test_scan_private_accepts_ordinary_output() -> None:
    assert probe.scan_private({"case": "task-flow", "path": "sub/AGENTS.md"}) == []


def _init_event(**overrides: object) -> dict[str, object]:
    event: dict[str, object] = {
        "type": "system",
        "subtype": "init",
        "cwd": "/fixture",
        "session_id": "01a29a2a-2e90-7051-9332-f73ef6235415",
        "tools": ["Bash", "Read", f"mcp__{_SECRETISH}__get"],
        "mcp_servers": [{"name": _SECRETISH, "status": "connected"}],
        "model": "claude-haiku-4-5-20251001",
        "permissionMode": "dontAsk",
        "slash_commands": ["cwaudit-command", _SECRETISH, "compact"],
        "skills": ["cwaudit-claude-skill", _SECRETISH],
        "claude_code_version": "2.1.354",
    }
    event.update(overrides)
    return event


def test_parse_init_event_reduces_host_names_to_counts() -> None:
    parsed = probe.parse_init_event(_stream(_init_event()), Path("/fixture"))
    assert parsed == {
        "claude_code_version": "2.1.354",
        "model": "claude-haiku-4-5-20251001",
        "permission_mode": "dontAsk",
        "cwd_kind": "fixture_root",
        "skills": {"known": ["cwaudit-claude-skill"], "other_count": 1},
        "slash_commands": {"known": ["cwaudit-command"], "other_count": 2},
        "mcp_servers": {"known": [], "other_count": 1},
        "tools": {"known": ["Bash", "Read"], "other_count": 1},
    }
    assert _SECRETISH not in json.dumps(parsed)


@pytest.mark.parametrize(
    ("cwd", "kind"),
    [
        ("/fixture/sub", "fixture_nested"),
        ("/fixture/.claude/worktrees/x", "linked_worktree"),
        ("/elsewhere", "other"),
        (None, "other"),
    ],
)
def test_parse_init_event_labels_the_cwd(cwd: object, kind: str) -> None:
    parsed = probe.parse_init_event(_stream(_init_event(cwd=cwd)), Path("/fixture"))
    assert parsed is not None
    assert parsed["cwd_kind"] == kind


def test_parse_init_event_never_echoes_unexpected_scalars() -> None:
    odd = _init_event(
        model=_SECRETISH, permissionMode=_SECRETISH, claude_code_version=_SECRETISH
    )
    parsed = probe.parse_init_event(_stream(odd), Path("/fixture"))
    assert parsed is not None
    assert parsed["model"] is None
    assert parsed["permission_mode"] is None
    assert parsed["claude_code_version"] is None


def test_parse_init_event_without_an_init_is_none() -> None:
    stream = 'not json\n[1]\n{"type":"result"}\n'
    assert probe.parse_init_event(stream, Path("/fixture")) is None


# ---- live argv --------------------------------------------------------------------


def _flag_value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def test_claude_argv_is_bounded() -> None:
    assert 0 < len(probe.CLAUDE_CASES) <= probe.MAX_CASES == 6
    for case in probe.CLAUDE_CASES:
        argv = probe.claude_argv(case)
        assert argv[:3] == ["claude", "-p", case.prompt]
        assert _flag_value(argv, "--max-budget-usd") == "0.25"
        assert _flag_value(argv, "--max-turns") == "3"
        assert _flag_value(argv, "--output-format") == "stream-json"
        assert "--no-session-persistence" in argv
        assert "--verbose" in argv
        assert not any(a.startswith("--dangerously") for a in argv)
        assert "bypassPermissions" not in argv


def test_codex_argv_is_bounded() -> None:
    assert 0 < len(probe.CODEX_CASES) <= probe.MAX_CASES
    for case in probe.CODEX_CASES:
        argv = probe.codex_argv(case)
        assert argv[:2] == ["codex", "exec"]
        assert argv[-1] == case.prompt
        assert {"--json", "--ephemeral"} <= set(argv)
        assert "approval_policy=never" in argv
        assert not any(a.startswith("--dangerously") for a in argv)
        for forbidden in ("--ignore-user-config", "--sandbox", "-s", "--trust"):
            assert forbidden not in argv


# ---- CLI ---------------------------------------------------------------------


class FakeRun:
    """A ``subprocess.run`` double for the harnesses; git goes to the sandbox."""

    def __init__(
        self, answer: Callable[[list[str]], subprocess.CompletedProcess[str]]
    ) -> None:
        self.answer = answer
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(
        self, argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), kwargs))
        return self.answer(argv)


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Opt in, build the fixture through sandboxed git, keep temp under tmp_path."""
    # The basetemp may sit inside this checkout, which the script refuses.
    monkeypatch.setattr(probe, "_CHECKOUT_ROOT", tmp_path / "checkout")
    parent = tmp_path / "parent"
    monkeypatch.setenv(probe.OPT_IN_ENV, "1")
    monkeypatch.setenv(probe.TMP_PARENT_ENV, str(parent))
    monkeypatch.setattr(probe, "_git", git_in)
    return parent


def _main(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    code = probe.main(list(args))
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    out = json.loads(captured.out)
    assert out["schema_version"] == 1
    assert probe.scan_private(out) == []
    return code, out


def _claude_answer(argv: list[str]) -> subprocess.CompletedProcess[str]:
    if argv[1:] == ["--version"]:
        return _completed("2.1.354 (Claude Code)\n")
    return _completed(
        _stream(
            _init_event(cwd="/nowhere"),
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": f"CWAUDIT-claude_md_quality_gates-root {_SECRETISH}",
                "total_cost_usd": 0.0123456,
            },
        )
    )


def test_claude_live_reports_each_case(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRun(_claude_answer)
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "outer")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "kept")
    code, out = _main(capsys, "claude-native", "--live")
    assert (code, out["status"], out["cli_version"]) == (0, "passed", "2.1.354")
    assert [c["case"] for c in out["cases"]] == [c.name for c in probe.CLAUDE_CASES]
    first = out["cases"][0]
    assert first["outcome"] == "worked"
    assert first["canaries"] == {"CWAUDIT-claude_md_quality_gates-root": 1}
    assert first["cost_usd"] == 0.0123
    assert first["denied_marker_created"] is False
    assert first["init"]["cwd_kind"] == "other"
    assert _SECRETISH not in json.dumps(out)
    for _, kwargs in fake.calls:
        assert kwargs["timeout"] == 120
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert "CLAUDE_CODE_SESSION_ID" not in kwargs["env"]
        assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == "kept"
    cwds = [Path(k["cwd"]).name for a, k in fake.calls if a[1] == "-p"]
    assert cwds.count("sub") == 1
    assert list(live.iterdir()) == []


@pytest.mark.parametrize(
    ("answer", "outcome", "error"),
    [
        (_completed("", 1), "untested", "no_start_event"),
        (
            _completed(_stream(_init_event(), {"type": "result", "is_error": True}), 1),
            "attempted_failed",
            "nonzero_exit",
        ),
        (
            _completed(_stream(_init_event(), {"type": "result", "is_error": True})),
            "attempted_failed",
            "turn_failed",
        ),
        (_completed(_stream(_init_event())), "attempted_failed", "turn_failed"),
    ],
    ids=["no-init", "nonzero", "error-result", "no-result"],
)
def test_claude_case_failures(
    live: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: subprocess.CompletedProcess[str],
    outcome: str,
    error: str,
) -> None:
    def _answer(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return _claude_answer(argv) if argv[1:] == ["--version"] else answer

    monkeypatch.setattr(subprocess, "run", FakeRun(_answer))
    code, out = _main(capsys, "claude-native", "--live")
    assert code == 0
    assert {(c["outcome"], c["error_code"]) for c in out["cases"]} == {(outcome, error)}


def _codex_answer(argv: list[str]) -> subprocess.CompletedProcess[str]:
    if argv[1:] == ["--version"]:
        return _completed("codex-cli 0.179.0\n")
    return _completed(
        _stream(
            {"type": "thread.started", "thread_id": "thr-1"},
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "aggregated_output": "CWAUDIT-review_md-root",
                },
            },
            {
                "type": "item.completed",
                "item": {"type": "reasoning", "text": "CWAUDIT-review_md-root"},
            },
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": f"CWAUDIT-agents_md-root {_SECRETISH}",
                },
            },
            {"type": "turn.completed"},
        )
    )


def test_codex_live_reports_only_what_the_agent_said(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRun(_codex_answer)
    monkeypatch.setattr(subprocess, "run", fake)
    code, out = _main(capsys, "codex-native", "--live")
    assert (code, out["status"], out["cli_version"]) == (0, "passed", "0.179.0")
    assert out["cases"][0] == {
        "case": probe.CODEX_CASES[0].name,
        "outcome": "worked",
        "error_code": None,
        "canaries": {"CWAUDIT-agents_md-root": 1},
        "command_count": 1,
    }
    assert _SECRETISH not in json.dumps(out)
    for _, kwargs in fake.calls:
        assert kwargs["timeout"] == 120
        assert kwargs["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize(
    ("events", "returncode", "outcome", "error"),
    [
        ([], 1, "untested", "no_start_event"),
        ([{"type": "thread.started"}], 1, "attempted_failed", "nonzero_exit"),
        (
            [{"type": "thread.started"}, {"type": "turn.failed"}],
            0,
            "attempted_failed",
            "turn_failed",
        ),
    ],
)
def test_codex_case_failures(
    live: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    events: list[dict[str, object]],
    returncode: int,
    outcome: str,
    error: str,
) -> None:
    def _answer(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[1:] == ["--version"]:
            return _codex_answer(argv)
        return _completed(_stream(*events), returncode)

    monkeypatch.setattr(subprocess, "run", FakeRun(_answer))
    _, out = _main(capsys, "codex-native", "--live")
    assert {(c["outcome"], c["error_code"]) for c in out["cases"]} == {(outcome, error)}


def test_a_timed_out_case_is_untested(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _answer(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[1:] == ["--version"]:
            return _codex_answer(argv)
        raise subprocess.TimeoutExpired(cmd="codex", timeout=120)

    monkeypatch.setattr(subprocess, "run", FakeRun(_answer))
    code, out = _main(capsys, "codex-native", "--live")
    assert code == 0
    assert {(c["outcome"], c["error_code"]) for c in out["cases"]} == {
        ("untested", "timeout")
    }


@pytest.mark.parametrize(
    "args", [("claude-native", "--live"), ("codex-native", "--live"), ("opencode",)]
)
@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError("gone"), _completed("garbled\n"), _completed("1.2.3\n", 1)],
)
def test_an_unusable_binary_is_untested_never_failed(
    live: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    failure: object,
) -> None:
    def _answer(_argv: list[str]) -> subprocess.CompletedProcess[str]:
        if isinstance(failure, Exception):
            raise failure
        assert isinstance(failure, subprocess.CompletedProcess)
        return failure

    fake = FakeRun(_answer)
    monkeypatch.setattr(subprocess, "run", fake)
    code, out = _main(capsys, *args)
    assert (code, out["status"], out["error_code"]) == (
        0,
        "untested",
        "cli_unavailable",
    )
    assert len(fake.calls) == 1


def test_opencode_reports_the_version_and_leaves_the_rest_untested(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRun(lambda _argv: _completed("2.3.2\n"))
    monkeypatch.setattr(subprocess, "run", fake)
    code, out = _main(capsys, "opencode")
    assert (code, out["status"], out["cli_version"]) == (0, "untested", "2.3.2")
    assert out["error_code"] == "no_driver"
    assert [argv for argv, _ in fake.calls] == [["opencode", "--version"]]


@pytest.mark.parametrize("args", [(), ("nope",), ("readers", "extra")])
def test_bad_usage_fails_without_launching(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
) -> None:
    fake = FakeRun(lambda _argv: _completed())
    monkeypatch.setattr(subprocess, "run", fake)
    code, out = _main(capsys, *args)
    assert (code, out["status"], out["error_code"]) == (1, "failed", "usage")
    assert fake.calls == []


@pytest.mark.parametrize(
    ("value", "args"),
    [
        (None, ("claude-native", "--live")),
        ("true", ("codex-native", "--live")),
        ("1", ("claude-native",)),
    ],
)
def test_live_needs_both_the_env_and_the_flag(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str | None,
    args: tuple[str, ...],
) -> None:
    if value is None:
        monkeypatch.delenv(probe.OPT_IN_ENV, raising=False)
    else:
        monkeypatch.setenv(probe.OPT_IN_ENV, value)
    fake = FakeRun(lambda _argv: _completed())
    monkeypatch.setattr(subprocess, "run", fake)
    code, out = _main(capsys, *args)
    assert code == 0
    assert out.items() >= _OPT_OUT.items()
    assert fake.calls == []


def test_private_text_in_a_result_fails_with_labels_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    leaked = probe._result("opencode", "passed", None, note="/home/someone")
    assert probe._emit(leaked) == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert (out["status"], out["error_code"]) == ("failed", "private_data")
    assert "someone" not in captured.out


def test_a_temp_parent_inside_the_checkout_is_refused(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inside = probe._CHECKOUT_ROOT / "never-created"
    monkeypatch.setenv(probe.TMP_PARENT_ENV, str(inside))
    fake = FakeRun(_codex_answer)
    monkeypatch.setattr(subprocess, "run", fake)
    code, out = _main(capsys, "codex-native", "--live")
    assert (code, out["error_code"]) == (1, "repo_setup_failed")
    assert not inside.exists()
    assert len(fake.calls) == 1


def test_a_git_failure_is_reported_and_the_repo_removed(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _boom(_repo: Path, *_args: str) -> str:
        raise subprocess.CalledProcessError(128, "git")

    monkeypatch.setattr(probe, "_git", _boom)
    code, out = _main(capsys, "readers")
    assert (code, out["error_code"]) == (1, "repo_setup_failed")
    assert list(live.iterdir()) == []


def test_git_runs_isolated_and_raises_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeRun(lambda _argv: _completed("out\n"))
    monkeypatch.setattr(subprocess, "run", fake)
    assert probe._git(tmp_path, "status") == "out"
    ((argv, kwargs),) = fake.calls
    assert argv[-1] == "status"
    assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
    monkeypatch.setattr(subprocess, "run", FakeRun(lambda _argv: _completed("", 128)))
    with pytest.raises(subprocess.CalledProcessError):
        probe._git(tmp_path, "status")


# ---- codex debug prompt-input ------------------------------------------------------


def _prompt_input_answer(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """The item shapes codex 0.179.0 printed for the fixture, values reduced."""
    agents = probe.FIXTURE_FILES["AGENTS.md"].branch
    texts = [
        "### Available skills\n"
        "- skill-creator: (file: r2/skill-creator/SKILL.md)\n"
        "- cwaudit-agents-skill: (file: r3/cwaudit-agents-skill/SKILL.md)\n"
        f"- {_SECRETISH}: (file: r1/{_SECRETISH}/SKILL.md)\n",
        "`sandbox_mode` is `read-only`: x\nApproval policy is currently never. y",
        f"# AGENTS.md instructions for /home/x\n{agents}",
        argv[-1],
    ]
    return _completed(
        json.dumps(
            [
                {"type": "additional_tools", "role": "developer", "tools": []},
                {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": t} for t in texts],
                },
            ]
        )
    )


def test_prompt_input_observation_is_reduced_and_hermetic(
    audit_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt = probe.render_reviewer_prompt(audit_repo)
    fake = FakeRun(_prompt_input_answer)
    monkeypatch.setattr(subprocess, "run", fake)
    home = tmp_path / "empty-home"
    seen = probe.observe_prompt_input(audit_repo, home, prompt)
    assert seen["error_code"] is None
    assert seen["skills"] == {"known": ["cwaudit-agents-skill"], "other_count": 2}
    assert seen["sandbox_mode"] == "read-only"
    assert seen["approval_policy"] == "never"
    canaries = seen["canaries"]
    assert isinstance(canaries, dict)
    assert canaries[probe.DUPLICATE_CANARY] == 2
    assert _SECRETISH not in json.dumps(seen)
    ((argv, kwargs),) = fake.calls
    assert argv[:3] == ["codex", "debug", "prompt-input"]
    assert kwargs["env"]["HOME"] == str(home)
    assert kwargs["env"]["CODEX_HOME"] == str(home / ".codex")
    assert (home / ".codex").is_dir()


@pytest.mark.parametrize(
    "answer",
    [_completed("", 1), _completed("not json"), _completed("{}")],
    ids=["nonzero", "malformed", "wrong-shape"],
)
def test_prompt_input_failure_is_untested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: subprocess.CompletedProcess[str],
) -> None:
    monkeypatch.setattr(subprocess, "run", FakeRun(lambda _argv: answer))
    seen = probe.observe_prompt_input(tmp_path, tmp_path / "home", "p")
    assert seen == {"outcome": "untested", "error_code": "prompt_input_failed"}


def test_readers_without_codex_keeps_native_apart(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(probe.OPT_IN_ENV)
    code, out = _main(capsys, "readers")
    assert (code, out["status"]) == (0, "passed")
    assert len(out["readers"]) == len(probe.SOURCES) * len(probe.PLACEMENTS)
    assert out["native_observations"] == {
        "codex_prompt_input": {"outcome": "untested", "error_code": "cli_unavailable"}
    }
    assert list(live.iterdir()) == []


@pytest.mark.binary_on_path("codex")
def test_readers_with_codex_observes_root_nested_and_reviewer_prompt(
    live: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[str, str]] = []

    def _observe(cwd: Path, _home: Path, prompt: str) -> dict[str, object]:
        seen.append((cwd.name, prompt.splitlines()[0]))
        return {"outcome": "worked"}

    monkeypatch.setattr(probe, "observe_prompt_input", _observe)
    _, out = _main(capsys, "readers")
    native = out["native_observations"]["codex_prompt_input"]
    assert list(native) == ["root", "nested", "root_with_cw_reviewer_prompt"]
    assert seen == [
        ("repo", "cwaudit"),
        ("sub", "cwaudit"),
        ("repo", "# Reviewer Role: Test Reviewer"),
    ]


# ---- real processes ----------------------------------------------------------


@pytest.fixture
def script_copy(tmp_path: Path) -> Path:
    """The script outside the checkout, so its temp parent may sit beside it."""
    copy = tmp_path / "isolated" / "scripts" / _SCRIPT.name
    copy.parent.mkdir(parents=True)
    shutil.copyfile(_SCRIPT, copy)
    return copy


def test_real_script_builds_its_own_repo_with_git_only_on_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    audit_repo: Path,
    script_copy: Path,
) -> None:
    git = shutil.which("git")
    assert git is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").symlink_to(git)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "decoy"))
    monkeypatch.setenv(probe.TMP_PARENT_ENV, str(tmp_path / "parent"))
    proc = run_guard_script_cli(script_copy, ["readers"])
    assert (proc.returncode, proc.stderr) == (0, "")
    out = json.loads(proc.stdout)
    monkeypatch.delenv("GIT_DIR")
    assert out["readers"] == probe.probe_readers(audit_repo)["readers"]
    assert out["native_observations"]["codex_prompt_input"]["outcome"] == "untested"
    assert not (tmp_path / "decoy").exists()


@pytest.mark.parametrize(
    ("args", "status"),
    [
        (("opencode",), "untested"),
        (("claude-native", "--live"), "skipped"),
        (("codex-native", "--live"), "untested"),
    ],
)
def test_non_reader_commands_run_without_cw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script_copy: Path,
    args: tuple[str, ...],
    status: str,
) -> None:
    """``-I -S`` drops site-packages, so ``cw`` cannot be imported in the child."""
    if args[0] == "codex-native":
        monkeypatch.setenv(probe.OPT_IN_ENV, "1")
    else:
        monkeypatch.delenv(probe.OPT_IN_ENV, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "no-binaries"))
    bare = [sys.executable, "-I", "-S"]
    missing = subprocess.run(
        [*bare, "-c", "import cw"], capture_output=True, text=True, check=False
    )
    assert "ModuleNotFoundError" in missing.stderr
    proc = subprocess.run(
        [*bare, str(script_copy), *args], capture_output=True, text=True, check=False
    )
    assert (proc.returncode, proc.stderr) == (0, "")
    assert json.loads(proc.stdout)["status"] == status


@pytest.mark.parametrize("command", ["claude-native", "codex-native"])
def test_real_script_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    stubs = [RecordingShim(tmp_path, name) for name in ("claude", "codex")]
    # Stubs lead the PATH; git and the stubs' own tools stay reachable.
    prepend_to_path(monkeypatch, stubs[0].bin_dir)
    monkeypatch.delenv(probe.OPT_IN_ENV, raising=False)
    proc = run_guard_script_cli(_SCRIPT, [command, "--live"])
    assert (proc.returncode, proc.stderr) == (0, "")
    assert json.loads(proc.stdout).items() >= _OPT_OUT.items()
    assert [stub.calls for stub in stubs] == [[], []]


def test_internal_error_hook_prints_only_the_fixed_object(
    capsys: pytest.CaptureFixture[str],
) -> None:
    probe._sanitized_excepthook(RuntimeError, RuntimeError("secret"), None)
    captured = capsys.readouterr()
    assert json.loads(captured.out)["error_code"] == "internal_error"
    assert "secret" not in captured.out + captured.err


def test_no_workflow_sets_the_opt_in() -> None:
    workflows = _SCRIPT.resolve().parents[1] / ".github" / "workflows"
    for path in [*workflows.glob("*.yml"), *workflows.glob("*.yaml")]:
        assert probe.OPT_IN_ENV not in path.read_text(encoding="utf-8"), path.name


def test_child_env_strips_git_and_outer_session_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_INDEX_FILE", "x")
    monkeypatch.setenv("CLAUDECODE", "1")
    env = probe._child_env()
    assert "GIT_INDEX_FILE" not in env
    assert "CLAUDECODE" not in env
    assert env["PATH"] == os.environ["PATH"]
