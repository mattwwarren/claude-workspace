"""Tests for ``arm-automerge --expect-base`` (#3985, the Claude lane).

The Claude Detector Guard reuses an OPEN PR by number. Without a base check, a
PR retargeted to another base would be armed and merged as this row's success.
``--expect-base`` makes the arm refuse, before any ``gh pr merge`` call, when the
PR's live ``baseRefName`` differs from the expected base, or cannot be read.

``main([...])`` runs in-process against a Python fake of ``gh`` (``run`` and
``_bounded`` are patched, as in ``test_prep_pr_finalize_ui_evidence``).
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests._tool_fakes import ARM_VIEW_ARMED, ARM_VIEW_OPEN
from tests.test_prep_pr_finalize import _mod

_SHA = "a" * 40
_PR = 7
_BASE_ARGV = ["gh", "pr", "view", str(_PR), "--json", "baseRefName"]
_MISMATCH_PREFIX = "pr_base_mismatch"
_UNREADABLE_PREFIX = "pr_base_unreadable"


def _done(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], rc, out, err)


@dataclass
class ScriptedGh:
    """A scripted ``gh``: the base read, the arm read-back and the merge.

    ``base_answer`` is what ``gh pr view N --json baseRefName`` returns: a
    completed process, or an exception to raise.
    """

    base_answer: subprocess.CompletedProcess[str] | BaseException = field(
        default_factory=lambda: _done(0, json.dumps({"baseRefName": "main"}))
    )
    calls: list[list[str]] = field(default_factory=list)
    armed: bool = False

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd == _BASE_ARGV:
            if isinstance(self.base_answer, BaseException):
                raise self.base_answer
            return self.base_answer
        if cmd[:3] == ["gh", "pr", "view"]:
            return _done(0, ARM_VIEW_ARMED if self.armed else ARM_VIEW_OPEN)
        if cmd[:3] == ["gh", "pr", "merge"]:
            self.armed = True
        return _done(0)

    def verbs(self) -> list[str]:
        return [cmd[2] for cmd in self.calls if cmd[:2] == ["gh", "pr"]]


@pytest.fixture
def repo(make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    return make_git_repo("repo")


def _install(monkeypatch: pytest.MonkeyPatch, fake: ScriptedGh) -> None:
    real_run = _mod.run
    real_bounded = _mod._bounded

    def _run(
        cmd: list[str],
        check: bool = False,
        capture: bool = True,
        *,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:1] == ["gh"]:
            return fake(cmd)
        return real_run(cmd, check, capture, cwd=cwd)

    def _bounded(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if cmd[:1] == ["gh"]:
            return fake(cmd)
        return real_bounded(cmd, cwd=cwd)

    monkeypatch.setattr(_mod, "run", _run)
    monkeypatch.setattr(_mod, "_bounded", _bounded)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")
    # The freeze guard has its own tests; keep it out of the base contract here.
    monkeypatch.setattr(_mod, "_merge_freeze_refusal", lambda _args, _repo: None)


def _arm(
    capsys: pytest.CaptureFixture[str], repo: Path, *, expect: str | None
) -> tuple[int, dict[str, object], str]:
    argv = [
        "arm-automerge",
        str(_PR),
        "--head-sha",
        _SHA,
        "--repo-path",
        str(repo),
        "--attempts",
        "1",
        "--backoff-seconds",
        "0",
    ]
    if expect is not None:
        argv += ["--expect-base", expect]
    code = _mod.main(argv)
    captured = capsys.readouterr()
    result = json.loads(captured.out) if captured.out.strip() else {}
    return code, result, captured.err


def _assert_refused(
    code: int, result: dict[str, object], fake: ScriptedGh, *, prefix: str
) -> str:
    assert code == 1
    assert result["status"] == "failed"
    assert result["attempts"] == 0
    assert result["detail"] == f"{prefix}: arm refused before any gh pr merge call"
    assert "merge" not in fake.verbs()
    stderr = result["gh_stderr"]
    assert isinstance(stderr, str)
    assert stderr.startswith(f"{prefix}:")
    return stderr


def test_a_mismatched_base_refuses_before_any_merge(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ScriptedGh(
        base_answer=_done(0, json.dumps({"baseRefName": "epic/9"})),
    )
    _install(monkeypatch, fake)
    code, result, err = _arm(capsys, repo, expect="main")
    stderr = _assert_refused(code, result, fake, prefix=_MISMATCH_PREFIX)
    assert "'epic/9'" in stderr
    assert "'main'" in stderr
    assert "Retarget the PR to 'main'" in stderr
    assert err.startswith(f"ERROR: {_MISMATCH_PREFIX}:")


def test_an_already_armed_pr_never_runs_the_base_guard(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``before_arm`` runs only after a read-back finds the PR unarmed (#3329)."""
    fake = ScriptedGh(
        base_answer=_done(0, json.dumps({"baseRefName": "epic/9"})), armed=True
    )
    _install(monkeypatch, fake)
    code, result, _ = _arm(capsys, repo, expect="main")
    assert code == 0
    assert result.get("status") != "failed"
    assert _BASE_ARGV not in fake.calls
    assert "merge" not in fake.verbs()


@pytest.mark.parametrize(
    ("answer", "prefix"),
    [
        (_done(0, json.dumps({"baseRefName": "epic/9"})), _MISMATCH_PREFIX),
        (_done(1, "", "HTTP 502"), _UNREADABLE_PREFIX),
    ],
    ids=["mismatch", "unreadable"],
)
def test_the_refusal_is_written_to_stderr_with_its_prefix(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: subprocess.CompletedProcess[str],
    prefix: str,
) -> None:
    fake = ScriptedGh(base_answer=answer)
    _install(monkeypatch, fake)
    code, result, err = _arm(capsys, repo, expect="main")
    _assert_refused(code, result, fake, prefix=prefix)
    assert err.startswith(f"ERROR: {prefix}:")
    assert "gh pr merge --auto failed" not in err


def test_the_base_is_compared_exactly(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ScriptedGh(base_answer=_done(0, json.dumps({"baseRefName": "Main"})))
    _install(monkeypatch, fake)
    code, result, _ = _arm(capsys, repo, expect="main")
    _assert_refused(code, result, fake, prefix=_MISMATCH_PREFIX)


def test_a_matching_base_reaches_the_merge(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ScriptedGh()
    _install(monkeypatch, fake)
    code, result, _ = _arm(capsys, repo, expect="main")
    assert code == 0
    assert "merge" in fake.verbs()
    assert result.get("status") != "failed"


@pytest.mark.parametrize(
    "answer",
    [
        _done(1, "", "HTTP 502"),
        _done(0, "not json"),
        _done(0, json.dumps({"number": _PR})),
        _done(0, json.dumps({"baseRefName": ""})),
        _done(0, json.dumps({"baseRefName": 42})),
        subprocess.TimeoutExpired(cmd=_BASE_ARGV, timeout=30),
        OSError("gh vanished"),
    ],
    ids=[
        "nonzero-exit",
        "bad-json",
        "missing-key",
        "empty-key",
        "non-string-key",
        "timeout",
        "oserror",
    ],
)
def test_an_unreadable_base_refuses(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: subprocess.CompletedProcess[str] | BaseException,
) -> None:
    fake = ScriptedGh(base_answer=answer)
    _install(monkeypatch, fake)
    code, result, _ = _arm(capsys, repo, expect="main")
    _assert_refused(code, result, fake, prefix=_UNREADABLE_PREFIX)


def test_without_the_flag_no_base_read_happens(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ScriptedGh(base_answer=_done(0, json.dumps({"baseRefName": "epic/9"})))
    _install(monkeypatch, fake)
    code, _, _ = _arm(capsys, repo, expect=None)
    assert code == 0
    assert _BASE_ARGV not in fake.calls
    assert "merge" in fake.verbs()


def test_the_base_guard_runs_before_the_freeze_guard(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = ScriptedGh(base_answer=_done(0, json.dumps({"baseRefName": "epic/9"})))
    _install(monkeypatch, fake)

    def _no_freeze(_args: object, _repo: object) -> None:
        msg = "freeze guard must not run for a wrong-base PR"
        raise AssertionError(msg)

    monkeypatch.setattr(_mod, "_merge_freeze_refusal", _no_freeze)
    code, result, _ = _arm(capsys, repo, expect="main")
    _assert_refused(code, result, fake, prefix=_MISMATCH_PREFIX)


def test_the_flag_help_is_pinned(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        _mod.main(["arm-automerge", "--help"])
    assert "--expect-base" in capsys.readouterr().out
