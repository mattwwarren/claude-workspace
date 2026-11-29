"""Tests for ``arm-automerge --require-ui-evidence`` (#3940).

Covers the flag and the stdlib-only ``utils/ui_evidence.py`` behind it.

The gate re-evaluates cw's FINALIZE Step 4d UI-evidence judgement at every
auto-fix arm call: a PR that changes UI files and has no screenshot or video in
its description (cw's own sections removed) is not armed. It runs inside
``arm_automerge``'s ``before_arm`` guard, so only a PR that is neither armed nor
merged reaches it, and it fails closed on anything it cannot read.

``main([...])`` runs in-process against a Python fake of ``gh`` (``run`` and
``_bounded`` are patched; git still runs for real in tmp repos). The stdlib-only
copy in ``.claude/scripts/utils/ui_evidence.py`` is pinned to the cw originals
by parity tests over a corpus.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from cw.review_adjudication import REVIEW_ADJUDICATION_HEADING
from cw.review_signoff import END_MARKER, START_MARKER
from cw.stage_verification import finalize_pr as cw_pr
from cw.stage_verification import finalize_ui_evidence as cw_ui
from tests._shared.cli_preflight import _write_project_config_yaml
from tests._tool_fakes import ARM_VIEW_ARMED, ARM_VIEW_OPEN
from tests.test_prep_pr_finalize import _mod

_SCRIPT = Path(__file__).resolve().parents[1] / ".claude" / "scripts"
_SHA = "a" * 40
_PR = 7
_UI_FILE = "frontends/app.tsx"
_NO_MEDIA = "Fixes the widget.\n"
_MEDIA = "Before/after: ![shot](https://example.test/a.png)\n"
_MISSING_EXACT = (
    f"ui_evidence_missing: PR #{_PR} changes UI files ({_UI_FILE}) and its"
    " description has no screenshot or video; not arming auto-merge."
    " A human attaches evidence, then arms it."
)
_UNREADABLE_DETAIL = "ui_evidence_unreadable: arm refused before any gh pr merge call"
_MISSING_DETAIL = "ui_evidence_missing: arm refused before any gh pr merge call"
_FILES_ARGV = [
    "gh",
    "api",
    "--paginate",
    f"repos/{{owner}}/{{repo}}/pulls/{_PR}/files?per_page=100",
    "--jq",
    ".[].filename",
]
# Captured from gh 2.103.3 asking for the files of a pull request that does not
# exist: exit 1, the API's JSON error on stdout, this line on stderr.
_API_404_OUT = (
    '{"message":"Not Found","documentation_url":'
    '"https://docs.github.com/rest/pulls/pulls#list-pull-requests-files",'
    '"status":"404"}'
)
_API_404_ERR = "gh: Not Found (HTTP 404)\n"

Answer = subprocess.CompletedProcess[str] | BaseException


def _done(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], rc, out, err)


@dataclass
class ScriptedGh:
    """A scripted ``gh``: the arm's read-back, the files, the body and the merge.

    The files answer is what ``--jq '.[].filename'`` prints: one raw UTF-8 name
    per line, unquoted, all pages concatenated.
    """

    files: list[str] = field(default_factory=list)
    body: object = _NO_MEDIA
    files_answer: Answer | None = None
    body_answer: Answer | None = None
    calls: list[list[str]] = field(default_factory=list)
    bounded: list[tuple[list[str], Path]] = field(default_factory=list)
    armed: bool = False

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[:2] == ["gh", "api"]:
            assert cmd == _FILES_ARGV
            listing = "".join(f"{f}\n" for f in self.files)
            return self._reply(self.files_answer, listing)
        if cmd[:3] == ["gh", "pr", "view"] and "body" in cmd:
            return self._reply(self.body_answer, json.dumps({"body": self.body}))
        if cmd[:3] == ["gh", "pr", "view"]:
            return _done(0, ARM_VIEW_ARMED if self.armed else ARM_VIEW_OPEN)
        if cmd[:3] == ["gh", "pr", "merge"]:
            self.armed = True
        return _done(0)

    @staticmethod
    def _reply(answer: Answer | None, default: str) -> subprocess.CompletedProcess[str]:
        if isinstance(answer, BaseException):
            raise answer
        return answer if answer is not None else _done(0, default)

    def verbs(self) -> list[str]:
        """``files`` / ``merge`` / ``view-body`` / ``view`` per call."""
        out = []
        for cmd in self.calls:
            verb = "files" if cmd[1] == "api" else cmd[2]
            out.append("view-body" if verb == "view" and "body" in cmd else verb)
        return out


@pytest.fixture
def repo(make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> Path:
    """The ``--repo-path`` repo, with inherited ``GIT_*`` variables removed."""
    for key in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(key)
    return make_git_repo("repo")


@pytest.fixture
def worktree(make_git_repo: Callable[..., Path], repo: Path) -> Path:
    """The PR worktree: a second repo, so its config can differ from ``repo``'s."""
    assert repo.is_dir()
    return make_git_repo("pr-worktree")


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
            fake.bounded.append((cmd, cwd))
            return fake(cmd)
        return real_bounded(cmd, cwd=cwd)

    monkeypatch.setattr(_mod, "run", _run)
    monkeypatch.setattr(_mod, "_bounded", _bounded)
    monkeypatch.setattr(_mod.shutil, "which", lambda _name: "/usr/bin/gh")


def _arm(
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path | None,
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
    if worktree is not None:
        argv += ["--require-ui-evidence", str(worktree)]
    code = _mod.main(argv)
    captured = capsys.readouterr()
    result = json.loads(captured.out) if captured.out.strip() else {}
    return code, result, captured.err


def _assert_refused(
    code: int, result: dict[str, object], fake: ScriptedGh, *, detail: str
) -> str:
    assert code == 1
    assert result["status"] == "failed"
    assert result["attempts"] == 0
    assert result["detail"] == detail
    assert "merge" not in fake.verbs()
    stderr = result["gh_stderr"]
    assert isinstance(stderr, str)
    return stderr


# --- the verdicts ---


def test_missing_evidence_refuses_before_any_merge(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    fake = ScriptedGh(files=[_UI_FILE, "README.md"], body=_NO_MEDIA)
    _install(monkeypatch, fake)

    code, result, stderr = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_MISSING_DETAIL)
    assert gh_stderr == _MISSING_EXACT
    assert f"ERROR: {_MISSING_EXACT}\n" in stderr
    assert fake.calls[-1][:3] == ["gh", "pr", "view"]


def test_media_in_the_description_reaches_the_merge(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    fake = ScriptedGh(files=[_UI_FILE], body=_MEDIA)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    assert (code, result["status"]) == (0, "armed")
    assert fake.verbs().count("merge") == 1


def test_no_ui_files_reaches_the_merge_without_reading_the_body(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    fake = ScriptedGh(files=["README.md", "src/app.py"], body=_NO_MEDIA)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    assert (code, result["status"]) == (0, "armed")
    assert "view-body" not in fake.verbs()
    assert fake.calls[0:1] == [
        ["gh", "pr", "view", str(_PR), "--json", "state,autoMergeRequest"]
    ]


@pytest.mark.parametrize(
    "path",
    [
        "frontends/__tests__/app.ts",
        "frontends/app.test.tsx",
        "frontends/app.spec.ts",
    ],
)
def test_test_paths_are_not_ui_files(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    path: str,
) -> None:
    fake = ScriptedGh(files=[path], body=_NO_MEDIA)
    _install(monkeypatch, fake)

    code, _result, _err = _arm(capsys, repo, worktree)

    assert code == 0
    assert "view-body" not in fake.verbs()


@pytest.mark.parametrize(
    "body",
    [
        "## Review adjudication\n\n![x](https://example.test/a.png)\n",
        "intro\n\n## Operator override\n\nsee user-attachments/1\n",
        f"{START_MARKER}\n<img src=x>\n{END_MARKER}\n",
        f"intro\n{START_MARKER}\n.mp4 recorded\n",
    ],
    ids=["adjudication", "override", "signoff-block", "unterminated-signoff"],
)
def test_media_only_inside_cw_sections_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    body: str,
) -> None:
    fake = ScriptedGh(files=[_UI_FILE], body=body)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_MISSING_DETAIL)
    assert gh_stderr.startswith("ui_evidence_missing:")


def test_media_outside_cw_sections_still_counts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    body = f"{_MEDIA}\n## Review adjudication\n\nnothing here\n"
    fake = ScriptedGh(files=[_UI_FILE], body=body)
    _install(monkeypatch, fake)

    code, _result, _err = _arm(capsys, repo, worktree)

    assert code == 0


def test_the_refusal_lists_at_most_five_files(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    files = [f"frontends/f{n}.ts" for n in range(7)]
    fake = ScriptedGh(files=files)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_MISSING_DETAIL)
    assert f"({', '.join(files[:5])})" in gh_stderr
    assert "f5.ts" not in gh_stderr


# --- the file list ---


@pytest.mark.parametrize(
    "path",
    ["frontends/Java \u57fa\u7840.tsx", 'frontends/say "hi".tsx'],
    ids=["non-ascii", "quote"],
)
def test_a_ui_file_git_would_quote_is_never_armed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    path: str,
) -> None:
    fake = ScriptedGh(files=[path], body=_NO_MEDIA)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_MISSING_DETAIL)
    assert path in gh_stderr


@pytest.mark.parametrize("count", [964, 2999], ids=["past-diff-limit", "under-cap"])
def test_a_large_file_list_without_ui_files_still_arms(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    count: int,
) -> None:
    fake = ScriptedGh(files=[f"src/f{n}.py" for n in range(count)])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    assert (code, result["status"]) == (0, "armed")
    assert fake.verbs().count("merge") == 1


@pytest.mark.parametrize("count", [3000, 3001])
def test_a_file_list_at_the_api_cap_refuses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    count: int,
) -> None:
    fake = ScriptedGh(files=[f"src/f{n}.py" for n in range(count)])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_UNREADABLE_DETAIL)
    assert gh_stderr == (
        f"ui_evidence_unreadable: PR #{_PR}: gh api pulls/files returned {count}"
        " files and the API stops at 3000, so the list may be truncated;"
        " not arming auto-merge."
    )
    assert "view-body" not in fake.verbs()


def test_the_file_list_and_body_are_read_where_the_arm_runs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    """gh fills ``{owner}/{repo}`` from its cwd, so it must be the arm's repo."""
    fake = ScriptedGh(files=[_UI_FILE], body=_MEDIA)
    _install(monkeypatch, fake)

    _arm(capsys, repo, worktree)

    cwds = {tuple(cmd): cwd for cmd, cwd in fake.bounded}
    body_argv = ("gh", "pr", "view", str(_PR), "--json", "body")
    assert cwds[tuple(_FILES_ARGV)] == cwds[body_argv] == repo.resolve()


# --- the config comes from the PR worktree, as cw reads it ---


def test_the_worktree_config_wins_over_the_repo_path_config(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    _write_project_config_yaml(repo, "ui_paths_regex: '^never-matches$'\n")
    _write_project_config_yaml(worktree, "ui_paths_regex: '\\.vue$'\n")
    fake = ScriptedGh(files=["src/app.vue"])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_MISSING_DETAIL)
    assert "src/app.vue" in gh_stderr


def test_a_repo_path_only_regex_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    _write_project_config_yaml(repo, "ui_paths_regex: '\\.vue$'\n")
    fake = ScriptedGh(files=["src/app.vue"])
    _install(monkeypatch, fake)

    code, _result, _err = _arm(capsys, repo, worktree)

    assert code == 0


@pytest.mark.parametrize(
    ("config", "path", "held"),
    [
        (None, "frontends/a.tsx", True),
        (None, "frontends/a.js", False),
        ("ui_paths_regex: '^$'\n", "frontends/a.tsx", False),
        ("ui_paths_regex: '\\.vue$'\n", "src/a.vue", True),
        ("ui_paths_regex: '\\.vue$'\n", "frontends/a.tsx", False),
        ("ui_paths_regex: '['\n", "frontends/a.tsx", True),
        ("ui_paths_regex: 5\n", "frontends/a.tsx", True),
        ("other: 1\n", "frontends/a.tsx", True),
        ("- a\n- b\n", "frontends/a.tsx", True),
    ],
    ids=[
        "default-held",
        "default-clear",
        "empty-regex",
        "custom-held",
        "custom-clear",
        "invalid-uses-default",
        "non-string-uses-default",
        "key-absent",
        "non-mapping",
    ],
)
def test_ui_paths_regex_behaves_as_in_cw(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    config: str | None,
    path: str,
    held: bool,
) -> None:
    if config is not None:
        _write_project_config_yaml(worktree, config)
    fake = ScriptedGh(files=[path])
    _install(monkeypatch, fake)

    code, _result, _err = _arm(capsys, repo, worktree)

    assert (code == 1) is held


# --- fail closed ---


@pytest.mark.parametrize(
    ("fake", "cause"),
    [
        (
            ScriptedGh(files_answer=_done(1, _API_404_OUT, _API_404_ERR)),
            "gh api pulls/files failed: gh: Not Found (HTTP 404)",
        ),
        (
            ScriptedGh(files_answer=_done(1, f"{_UI_FILE}\n")),
            "gh api pulls/files failed: exit 1",
        ),
        (
            ScriptedGh(files=[_UI_FILE], body_answer=_done(1, "", "nope")),
            "gh pr view --json body failed: nope",
        ),
        (
            ScriptedGh(files=[_UI_FILE], body=None),
            "gh pr view --json body returned no body string",
        ),
        (
            ScriptedGh(files=[_UI_FILE], body=7),
            "gh pr view --json body returned no body string",
        ),
        (
            ScriptedGh(files=[_UI_FILE], body_answer=_done(0, "not json")),
            "gh pr view --json body returned no body string",
        ),
        (
            ScriptedGh(files_answer=subprocess.TimeoutExpired("gh", 30.0)),
            "gh timed out after 30s",
        ),
        (ScriptedGh(files_answer=OSError("no gh")), "gh could not run: no gh"),
    ],
    ids=[
        "files-fails",
        "files-fails-midway",
        "body-fails",
        "body-null",
        "body-not-a-string",
        "body-not-json",
        "timeout",
        "oserror",
    ],
)
def test_an_unreadable_input_refuses_to_arm(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
    fake: ScriptedGh,
    cause: str,
) -> None:
    _install(monkeypatch, fake)

    code, result, stderr = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_UNREADABLE_DETAIL)
    expected = f"ui_evidence_unreadable: PR #{_PR}: {cause}; not arming auto-merge."
    assert gh_stderr == expected
    assert f"ERROR: {expected}\n" in stderr


def test_a_worktree_outside_any_git_tree_refuses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    fake = ScriptedGh(files=[])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, plain)

    gh_stderr = _assert_refused(code, result, fake, detail=_UNREADABLE_DETAIL)
    assert gh_stderr == (
        f"ui_evidence_unreadable: PR #{_PR}: {plain} is not inside a git work tree;"
        " not arming auto-merge."
    )
    assert "files" not in fake.verbs()


def test_an_unreadable_config_refuses_before_any_file_list(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    config = worktree / ".claude" / "project-config.yaml"
    config.mkdir(parents=True)
    fake = ScriptedGh(files=[_UI_FILE])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_UNREADABLE_DETAIL)
    assert gh_stderr == (
        f"ui_evidence_unreadable: PR #{_PR}: cannot read {config.resolve()};"
        " not arming auto-merge."
    )
    assert "files" not in fake.verbs()


def test_an_unparseable_config_refuses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    _write_project_config_yaml(worktree, "a: [unterminated\n")
    fake = ScriptedGh(files=[_UI_FILE])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_UNREADABLE_DETAIL)
    config = worktree.resolve() / ".claude" / "project-config.yaml"
    assert f"PR #{_PR}: cannot parse {config};" in gh_stderr


def test_a_config_naming_the_key_without_pyyaml_refuses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    _write_project_config_yaml(worktree, "ui_paths_regex: '\\.vue$'\n")
    monkeypatch.setattr(_mod, "yaml", None)
    fake = ScriptedGh(files=["src/app.vue"])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    gh_stderr = _assert_refused(code, result, fake, detail=_UNREADABLE_DETAIL)
    config = worktree.resolve() / ".claude" / "project-config.yaml"
    assert (
        f"PR #{_PR}: {config} declares ui_paths_regex but PyYAML is unavailable;"
        in gh_stderr
    )


def test_without_pyyaml_a_config_without_the_key_uses_the_default(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    _write_project_config_yaml(worktree, "other: 1\n")
    monkeypatch.setattr(_mod, "yaml", None)
    fake = ScriptedGh(files=[_UI_FILE])
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    _assert_refused(code, result, fake, detail=_MISSING_DETAIL)


# --- the flag is opt-in and the guard runs only for an un-armed PR ---


def test_without_the_flag_the_gate_makes_no_gh_call(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
) -> None:
    fake = ScriptedGh(files=[_UI_FILE], body=_NO_MEDIA)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, None)

    assert (code, result["status"]) == (0, "armed")
    assert "files" not in fake.verbs()
    assert "view-body" not in fake.verbs()


def test_an_already_armed_pr_succeeds_with_no_gate_call(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    fake = ScriptedGh(files=[_UI_FILE], body=_NO_MEDIA, armed=True)
    _install(monkeypatch, fake)

    code, result, _err = _arm(capsys, repo, worktree)

    assert (code, result["status"]) == (0, "armed")
    assert fake.verbs() == ["view"]


def test_the_ui_gate_runs_before_the_merge_freeze_guard(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    fake = ScriptedGh(files=[_UI_FILE])
    _install(monkeypatch, fake)
    freeze_calls: list[str] = []
    monkeypatch.setattr(
        _mod, "_merge_freeze_refusal", lambda *_a: freeze_calls.append("x")
    )

    code, _result, _err = _arm(capsys, repo, worktree)

    assert code == 1
    assert freeze_calls == []


def test_a_passing_gate_still_runs_the_merge_freeze_guard(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    repo: Path,
    worktree: Path,
) -> None:
    fake = ScriptedGh(files=["README.md"])
    _install(monkeypatch, fake)
    freeze_calls: list[str] = []
    monkeypatch.setattr(
        _mod, "_merge_freeze_refusal", lambda *_a: freeze_calls.append("x")
    )

    code, _result, _err = _arm(capsys, repo, worktree)

    assert code == 0
    assert freeze_calls == ["x"]


def test_the_flag_help_is_the_pinned_text(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _mod.main(["arm-automerge", "--help"])
    assert excinfo.value.code == 0
    # argparse re-wraps help (and may break at a hyphen), so compare sans blanks.
    text = "".join(capsys.readouterr().out.split())
    assert "--require-ui-evidencePR_WORKTREE" in text
    expected = (
        "Refuse to arm a PR that changes UI files and has no screenshot or video"
        " in its description. PR_WORKTREE is a path inside the PR branch's"
        " worktree: ui_paths_regex is read from that worktree's"
        " .claude/project-config.yaml, whatever --repo-path says. Refuses when"
        " the config, file list or description cannot be read."
    )
    assert "".join(expected.split()) in text


# --- installed layout: a new utils/ file is missing beside the per-file link ---


def test_the_installed_symlink_layout_imports_utils_from_the_real_scripts_dir(
    tmp_path: Path,
) -> None:
    global_scripts = tmp_path / "global" / "scripts"
    global_utils = global_scripts / "utils"
    global_utils.mkdir(parents=True)
    (global_scripts / "prep_pr_finalize.py").symlink_to(_SCRIPT / "prep_pr_finalize.py")
    for name in ("__init__.py", "runtime_paths.py"):
        (global_utils / name).symlink_to(_SCRIPT / "utils" / name)
    assert not (global_utils / "ui_evidence.py").exists()
    claude_dir = tmp_path / "home" / ".claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "scripts").symlink_to(global_scripts, target_is_directory=True)
    launcher = claude_dir / "scripts" / "prep_pr_finalize.py"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    result = subprocess.run(
        [sys.executable, str(launcher), "arm-automerge", "--help"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "--require-ui-evidence" in result.stdout


# --- parity with cw's own gate ---

_ui = _mod.ui_evidence

_BODY_CORPUS = [
    "",
    "plain text",
    _MEDIA,
    "<img src='x'>",
    "see user-attachments/assets/1",
    "clip.webm and clip.mp4",
    "## Review adjudication\n\n![x](y)\n\n## Other\n![z](w)\n",
    "## Review adjudication  \r\n\r\n![x](y)\r\n## Next\r\ntext\r\n",
    "## Operator override\n\n.mp4\n",
    "text\n## Operator override extra\n![x](y)\n",
    "inline ## Review adjudication mention ![x](y)",
    f"intro\n{START_MARKER}\n![x](y)\n{END_MARKER}\ntail ![k](l)\n",
    f"intro\n{START_MARKER}\n![x](y)\n",
    f"intro\n{END_MARKER}\n![x](y)\n",
    f"## Review adjudication\n\n![a](b)\n  {START_MARKER}\n![c](d)\n{END_MARKER}\n",
    "## Review adjudication\n\n![a](b)\n## Review adjudication\n\n![c](d)\n",
    f"## Operator override\nx {START_MARKER} y\n![q](r)\n",
]


def test_constants_match_cw() -> None:
    assert _ui.MISSING == cw_ui.UI_EVIDENCE_MISSING
    assert _ui.UNREADABLE == cw_ui.UI_EVIDENCE_UNREADABLE
    assert _ui.CONFIG_KEY == cw_ui._CONFIG_KEY
    assert _ui.DEFAULT_UI_PATHS == cw_ui._DEFAULT_UI_PATHS
    assert _ui.TEST_PATHS.pattern == cw_ui._TEST_PATHS.pattern
    assert _ui.MEDIA.pattern == cw_ui._MEDIA.pattern
    assert _ui.REVIEW_ADJUDICATION_HEADING == REVIEW_ADJUDICATION_HEADING
    assert _ui.OVERRIDE_HEADING == cw_pr.OVERRIDE_HEADING
    assert _ui.SIGNOFF_PREFIX == cw_pr._SIGNOFF_PREFIX
    assert _ui.START_MARKER == START_MARKER
    assert _ui.END_MARKER == END_MARKER
    assert _ui._NEXT_REGION.pattern == cw_pr._NEXT_REGION.pattern


@pytest.mark.parametrize("body", _BODY_CORPUS)
def test_strip_cw_regions_matches_cw(body: str) -> None:
    assert _ui.strip_cw_regions(body) == cw_pr.strip_cw_regions(body)


@pytest.mark.parametrize("body", _BODY_CORPUS)
def test_the_media_verdict_matches_cw(body: str) -> None:
    ours = _ui.MEDIA.search(_ui.strip_cw_regions(body)) is None
    verdict = cw_ui.check_ui_evidence(
        cw_ui.UiFiles(paths=("frontends/a.ts",)), body=cw_pr.strip_cw_regions(body)
    )

    assert ours is verdict.hold


@pytest.mark.parametrize(
    "config",
    [
        None,
        "ui_paths_regex: '^$'\n",
        "ui_paths_regex: '\\.vue$'\n",
        "ui_paths_regex: '['\n",
        "ui_paths_regex: 5\n",
        "other: 1\n",
        "- a\n",
    ],
)
def test_the_regex_resolution_matches_cw(tmp_path: Path, config: str | None) -> None:
    if config is not None:
        _write_project_config_yaml(tmp_path, config)

    ours = _ui._ui_regex(tmp_path / ".claude" / "project-config.yaml", _mod.yaml)

    assert ours.pattern == cw_ui._ui_regex(tmp_path)[0].pattern
