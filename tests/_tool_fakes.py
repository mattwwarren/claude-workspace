"""Shared fakes for every external tool the unit tier must not launch (#3078).

The tool launch guard (``tests/_host_probe_guard.py``) refuses an unmocked
launch of ``gh``, ``claude``, ``codex``, ``opencode``, ``uv`` or
``pre-commit`` and names this module in its error. Each tool is faked at the
seam its callers already patch, so this is a family of seam-specific fakes,
not one class:

``gh``
    :class:`FakeGh` (the ``cw.sprint`` ``GhSurface`` double),
    :class:`FakePostCommentGh` (``cw.tracker_post`` posting),
    :class:`ReadyGh` (``prep_pr_finalize.run`` for ``gh pr ready``),
    :class:`FakeGhComment` (``cw.gh._sp.run`` for ``gh issue comment``),
    :class:`FakeGhCli` (a generic scripted ``subprocess.run``),
    :class:`StatefulGhCli` (the same with a comment thread and a PR list), the
    ``stub_gh*`` shell shims for workflow and script tests, and
    ``FakeGhHead`` (defined in ``tests/_changelog_repair_helpers.py``,
    re-exported lazily below).
``claude``
    ``FakeNativeDaemonClient`` (the ``claude --bg`` daemon, re-exported from
    ``cw.native_daemon``) and :func:`fake_claude_cli` for one-shot calls.
``codex``
    ``FakeFireAndForgetRunner`` (re-exported from ``cw.executor.core``), the
    :func:`fake_codex_job_runner` fixture. The tracker-IO turn (#3057) runs
    through ``cw.codex_runner.FakeCodexRunner``; :func:`marked_parts` and
    :func:`tracker_io_turn_result` build its emitted parts and result JSON.
``opencode``, ``uv``, ``pre-commit``
    :func:`fake_opencode_cli`, :func:`fake_uv_cli` and
    :func:`fake_pre_commit_cli`, recording shims built on
    :class:`RecordingShim`, plus :func:`stub_uv_by_cwd` (a ``uv`` shim that
    replies by its working directory, for codex IMPL gate 4).

A shim lives in ``tmp_path/bin``, inside the test root, so the launch guard
lets it run by bare name once its directory leads ``PATH``. Put it there with
:func:`path_with_stub` (write the stub and lead ``PATH`` with its directory) or
:func:`prepend_to_path` (a directory already in hand); do not open-code
``monkeypatch.setenv("PATH", ...)`` -- ``tests/test_tool_fakes.py`` fails on it.

This module never imports ``tests.conftest``: ``tests/_shared/autouse_isolation.py``
imports it.
``FakeGhHead`` is re-exported through a module ``__getattr__`` because its
home module imports ``tests.conftest`` at its top.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import importlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw._lock_guard import HeldLock, held_locks
from cw.codex_runner import CodexRunResult
from cw.executor.core import FakeFireAndForgetRunner
from cw.gh import (
    GhFailure,
    IssueCreateResult,
    LabelledIssue,
    LabelledIssuesLookup,
    agent_marked_body,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.tracker_io import READBACK_WINDOW
from tests._host_probe_guard import blocked_binary

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

# Either flavour of finished process a fake ``subprocess.run`` hands back.
_Completed = subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]

__all__ = [
    "ARM_VIEW_ARMED",
    "ARM_VIEW_OPEN",
    "FINALIZE_COMMENT_ID",
    "GATE_WORKTREE_GLOB",
    "GH_ARG_SEPARATOR",
    "GH_CALLS_FILE",
    "GH_UNAUTHENTICATED",
    "AbsentToolCli",
    "ArmStep",
    "FakeCwCli",
    "FakeFireAndForgetRunner",
    "FakeGh",
    "FakeGhCli",
    "FakeGhComment",
    "FakeNativeDaemonClient",
    "FakePostCommentGh",
    "FinalizeGhCli",
    "GhReply",
    "ReadyGh",
    "RecordingShim",
    "ScriptStub",
    "ScriptedCodexRunner",
    "StatefulGhCli",
    "any_call",
    "argv_has",
    "assert_gh_calls",
    "codex_usage_stdout",
    "editing_reply",
    "fake_claude_cli",
    "fake_codex_job_runner",
    "fake_opencode_cli",
    "fake_pre_commit_cli",
    "fake_uv_cli",
    "finalize_describe_reply",
    "finalize_document",
    "finalize_turn_result",
    "gh",
    "gh_calls",
    "impl_sentinel",
    "impl_turn_result",
    "marked_parts",
    "path_with_stub",
    "plan_sentinel",
    "plan_turn_result",
    "prepend_to_path",
    "read_calls",
    "restore_real_run",
    "shim_env",
    "station_findings_doc",
    "stdin_contains",
    "stub_cw_cli",
    "stub_gh",
    "stub_gh_api_routes",
    "stub_gh_arm",
    "stub_gh_issue_create",
    "stub_gh_issue_list",
    "stub_gh_recording",
    "stub_prep_pr_finalize",
    "stub_uv_by_cwd",
    "tracker_io_refresh_result",
    "tracker_io_turn_result",
    "write_bin_stub",
]

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PREP_PR_FINALIZE = _REPO_ROOT / ".claude" / "scripts" / "prep_pr_finalize.py"

# ``subprocess.run`` as it was at import, before any test patched it.
_REAL_RUN: Callable[..., _Completed] = subprocess.run

# Names re-exported lazily (attribute -> module) to dodge an import cycle.
# Kept out of ``__all__``: a star-import would resolve them eagerly.
_LAZY_EXPORTS = {"FakeGhHead": "tests._changelog_repair_helpers"}


def __getattr__(name: str) -> object:
    """Resolve the lazily re-exported names (PEP 562)."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    module = importlib.import_module(module_name)
    return getattr(module, name)


# --- Shell shims ---------------------------------------------------------------

# Side file (next to a recording stub) appended to once per invocation; each
# arg is terminated by the ASCII unit separator so args with spaces round-trip.
GH_CALLS_FILE = "gh.calls"
GH_ARG_SEPARATOR = "\x1f"

# One scripted ``gh pr merge`` outcome for ``stub_gh_arm``: (exit code, stderr
# text, ``gh pr view`` JSON the PR reads back as once this merge has run --
# ``None`` leaves the read-back unchanged).
ArmStep = tuple[int, str, str | None]

ARM_VIEW_OPEN = '{"state":"OPEN","autoMergeRequest":null,"baseRefName":"main"}'
ARM_VIEW_ARMED = (
    '{"state":"OPEN","autoMergeRequest":{"mergeMethod":"SQUASH"},"baseRefName":"main"}'
)

# The ``.author.login`` the workflow-issue stubs keep (the Actions bot).
GITHUB_ACTIONS_AUTHOR = "app/github-actions"

_RECORD_ARGV_LINES = (
    'for a in "$@"; do printf \'%s\\037\' "$a"; done >> "$DIR/{calls}"',
    "printf '\\n' >> \"$DIR/{calls}\"",
)


def _recording_prelude() -> str:
    """Script lines that log the stub's argv to ``gh.calls`` beside it."""
    lines = [
        'DIR=$(dirname "$0")',
        *(line.format(calls=GH_CALLS_FILE) for line in _RECORD_ARGV_LINES),
    ]
    return "\n".join(lines) + "\n"


def _capture_option(option: str, variable: str) -> str:
    """Script lines that set *variable* to the argument following *option*."""
    return (
        f"{variable}=\n"
        "previous=\n"
        'for arg in "$@"; do\n'
        f'  if [ "$previous" = "{option}" ]; then\n'
        f'    {variable}="$arg"\n'
        "    break\n"
        "  fi\n"
        '  previous="$arg"\n'
        "done\n"
    )


# Characters a ``RecordingShim`` response key may not carry: it is spliced
# into a double-quoted ``case`` pattern.
_UNSAFE_KEY_CHARS = frozenset('"$`\\*?[')


def write_bin_stub(tmp_path: Path, name: str, body: str) -> Path:
    """Write ``body`` as an executable ``name`` in ``tmp_path/bin``; return the dir.

    The shared mechanics behind every shell shim here, so a new one differs
    only in its script body.
    """
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    stub = fake_bin / name
    stub.write_text(body)
    stub.chmod(0o755)
    return fake_bin


def prepend_to_path(
    monkeypatch: pytest.MonkeyPatch, bin_dir: Path, *, keep_existing: bool = True
) -> Path:
    """Put *bin_dir* first on ``PATH``, ahead of the current ``PATH``.

    The value is ``bin_dir`` + ``os.pathsep`` + current ``PATH``;
    ``keep_existing=False`` replaces ``PATH`` with ``str(bin_dir)``. Returns
    *bin_dir*. The change is undone with the rest of *monkeypatch*.
    """
    if keep_existing:
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    else:
        monkeypatch.setenv("PATH", str(bin_dir))
    return bin_dir


def path_with_stub(
    monkeypatch: pytest.MonkeyPatch,
    base: Path,
    name: str,
    body: str,
    *,
    keep_existing: bool = True,
) -> Path:
    """:func:`write_bin_stub` ``(base, name, body)``, then lead ``PATH`` with its dir.

    Pass a ``tempfile`` directory as *base* to put the stub outside the pytest
    basetemp (emulating a host install under the launch guard). Returns the bin
    dir (``base / "bin"``).
    """
    bin_dir = write_bin_stub(base, name, body)
    return prepend_to_path(monkeypatch, bin_dir, keep_existing=keep_existing)


def read_calls(fake_bin: Path, calls_file: str) -> list[list[str]]:
    """Every argv a recording shim logged to *calls_file*; ``[]`` if none."""
    log = fake_bin / calls_file
    if not log.exists():
        return []
    # One record per line; each arg ends with the separator, so the trailing
    # empty field is dropped.
    records = log.read_text(encoding="utf-8").split("\n")[:-1]
    return [record.split(GH_ARG_SEPARATOR)[:-1] for record in records]


def stub_gh(tmp_path: Path, *, exit_code: int, stdout: str = "") -> Path:
    """Write a ``gh`` stub with a fixed exit and stdout; return its bin dir."""
    # Quoted heredoc ('GH_STDOUT_EOF') -- no shell interpolation of `stdout`'s
    # contents, matching how a real `gh` payload is opaque data.
    return write_bin_stub(
        tmp_path,
        "gh",
        f"#!/bin/sh\n{_recording_prelude()}"
        f"cat <<'GH_STDOUT_EOF'\n{stdout}GH_STDOUT_EOF\nexit {exit_code}\n",
    )


def stub_gh_recording(
    tmp_path: Path, *, view_exit: int = 0, create_exit: int = 0, other_exit: int = 0
) -> Path:
    """Write a ``gh`` stub that records argv and returns scripted exit codes (#1626).

    Every invocation appends its argv to ``gh.calls`` beside the stub (read it
    back with :func:`gh_calls`). The exit code is chosen per subcommand:
    ``release view`` -> ``view_exit``, ``release create`` -> ``create_exit``,
    anything else -> ``other_exit``.
    """
    lines = [
        "#!/bin/sh",
        'DIR=$(dirname "$0")',
        *(line.format(calls=GH_CALLS_FILE) for line in _RECORD_ARGV_LINES),
        'case "$1 $2" in',
        f'  "release view") exit {view_exit};;',
        f'  "release create") exit {create_exit};;',
        f"  *) exit {other_exit};;",
        "esac",
    ]
    return write_bin_stub(tmp_path, "gh", "\n".join(lines) + "\n")


def gh_calls(fake_bin: Path) -> list[list[str]]:
    """Every argv a recording ``gh`` stub logged, in call order; ``[]`` if none."""
    return read_calls(fake_bin, GH_CALLS_FILE)


def shim_env(fake_bin: Path, **extra: str) -> dict[str, str]:
    """``extra_env`` putting *fake_bin* ahead of the system tools on ``PATH``."""
    return {"PATH": f"{fake_bin}:/usr/bin:/bin", **extra}


def assert_gh_calls(fake_bin: Path, expected: list[list[str]]) -> None:
    """Assert the recording stub saw exactly *expected*, and saw something."""
    calls = gh_calls(fake_bin)
    assert calls, "the gh shim recorded no calls -- is it first on PATH?"
    assert calls == expected


def stub_gh_arm(
    tmp_path: Path, steps: Sequence[ArmStep], *, initial_view: str = ARM_VIEW_OPEN
) -> Path:
    """Write a stateful ``gh`` stub for ``arm-automerge`` tests (#2576).

    Records argv like :func:`stub_gh_recording`. Each ``pr merge`` bumps a
    counter file and replays step N of *steps* (the last step repeats once
    they run out): it prints the step's stderr, copies the step's view JSON
    over ``view.json`` when it has one, and exits with the step's code.
    ``pr view`` cats ``view.json`` (*initial_view* until a merge step replaces
    it); any other subcommand exits 0.
    """
    assert steps, "stub_gh_arm needs at least one scripted pr merge step"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    for index, (exit_code, stderr, view) in enumerate(steps, start=1):
        (fake_bin / f"step{index}.exit").write_text(str(exit_code))
        (fake_bin / f"step{index}.stderr").write_text(stderr)
        if view is not None:
            (fake_bin / f"step{index}.view").write_text(view)
    (fake_bin / "view.json").write_text(initial_view)
    lines = [
        "#!/bin/sh",
        'DIR=$(dirname "$0")',
        *(line.format(calls=GH_CALLS_FILE) for line in _RECORD_ARGV_LINES),
        'case "$1 $2" in',
        '  "pr view") cat "$DIR/view.json"; exit 0;;',
        '  "pr merge")',
        '    n=$(cat "$DIR/merge.count" 2>/dev/null || echo 0)',
        "    n=$((n + 1))",
        '    printf \'%s\' "$n" > "$DIR/merge.count"',
        f'    if [ "$n" -gt {len(steps)} ]; then n={len(steps)}; fi',
        '    cat "$DIR/step$n.stderr" >&2',
        '    if [ -f "$DIR/step$n.view" ]; then'
        ' cp "$DIR/step$n.view" "$DIR/view.json"; fi',
        '    exit "$(cat "$DIR/step$n.exit")";;',
        "  *) exit 0;;",
        "esac",
    ]
    return write_bin_stub(tmp_path, "gh", "\n".join(lines) + "\n")


def stub_gh_ci(
    tmp_path: Path,
    *,
    pr: Mapping[str, Any] | None,
    check_runs: Sequence[Mapping[str, Any]] | None,
    statuses: Sequence[Mapping[str, Any]] | None,
    branch_rules: Sequence[Mapping[str, Any]] | None = None,
    ruleset: Mapping[str, Any] | None = None,
    branch: Mapping[str, Any] | None = None,
) -> Path:
    """Write a read-only ``gh`` stub answering the CI-evidence reads (#3618).

    Serves what ``prep_pr_state.py`` asks of GitHub, from canned data:
    ``pr view`` prints *pr* (``headRefOid``/``baseRefName``/``state``),
    ``api repos/.../commits/<sha>/check-runs`` prints a ``check_runs`` page of
    *check_runs* and ``api repos/.../commits/<sha>/status`` a ``statuses``
    page of *statuses*. The stub does no ``check_name`` filtering (the script
    refilters by name itself). The required-check reads (#4539) are
    ``api .../rules/branches/<base>`` (*branch_rules*), ``api .../rulesets/<id>``
    (*ruleset*) and ``api .../branches/<base>`` (*branch*, the protection
    summary). A ``None`` argument makes that read exit 1, the
    way an unreachable GitHub does. Every call is logged (:func:`gh_calls`);
    any other subcommand exits 2.
    """
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    pages = {
        "pr.json": pr,
        "runs.json": (
            None
            if check_runs is None
            else {"total_count": len(check_runs), "check_runs": list(check_runs)}
        ),
        "status.json": (
            None
            if statuses is None
            else {"total_count": len(statuses), "statuses": list(statuses)}
        ),
        "rules.json": None if branch_rules is None else list(branch_rules),
        "ruleset.json": ruleset,
        "branch.json": branch,
    }
    for name, payload in pages.items():
        if payload is not None:
            (fake_bin / name).write_text(json.dumps(payload), encoding="utf-8")
    lines = [
        "#!/bin/sh",
        'DIR=$(dirname "$0")',
        *(line.format(calls=GH_CALLS_FILE) for line in _RECORD_ARGV_LINES),
        "serve() {",
        '  if [ -f "$DIR/$1" ]; then cat "$DIR/$1"; exit 0; fi',
        "  exit 1",
        "}",
        'case "$1 $2" in',
        '  "pr view") serve pr.json;;',
        '  "api -X")',
        '    case "$4" in',
        "      */check-runs) serve runs.json;;",
        "      */status) serve status.json;;",
        # Before */branches/*, which matches a rules/branches path too.
        "      */rules/branches/*) serve rules.json;;",
        "      */rulesets/*) serve ruleset.json;;",
        "      */branches/*) serve branch.json;;",
        "    esac;;",
        "esac",
        'echo "unexpected gh invocation: $@" >&2',
        "exit 2",
    ]
    return write_bin_stub(tmp_path, "gh", "\n".join(lines) + "\n")


def stub_gh_issue_create(tmp_path: Path) -> Path:
    """``gh`` stub accepting only ``issue create``; writes ``--body`` to a file.

    The body lands in ``tmp_path/created-body.txt``. Any other subcommand, or
    a create without ``--body``, exits 2.
    """
    return write_bin_stub(
        tmp_path,
        "gh",
        "#!/bin/sh\n"
        f"{_recording_prelude()}"
        'if [ "$1 $2" != "issue create" ]; then\n'
        '  echo "unexpected gh invocation: $@" >&2\n'
        "  exit 2\n"
        "fi\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "--body" ]; then\n'
        "    shift\n"
        '    printf "%s" "$1" > "$(dirname "$0")/../created-body.txt"\n'
        "    exit 0\n"
        "  fi\n"
        "  shift\n"
        "done\n"
        'echo "missing --body" >&2\n'
        "exit 2\n",
    )


def stub_gh_issue_list(
    tmp_path: Path,
    *,
    list_json: str,
    author: str = GITHUB_ACTIONS_AUTHOR,
    other_calls: str = "reject",
) -> Path:
    """``gh`` stub that runs the workflow's real ``--jq`` filter over *list_json*.

    ``issue list`` must carry ``--app github-actions`` and a ``--jq`` filter;
    the stub keeps only issues authored by *author* (what ``--app`` does on
    GitHub) and pipes them through the filter, so a malformed or inverted
    workflow filter fails the test. Any other subcommand is rejected (exit 2)
    when *other_calls* is ``"reject"``, or appended to ``tmp_path/gh-calls.log``
    and accepted when it is ``"log"``.
    """
    if other_calls == "reject":
        other = '  echo "unexpected gh invocation: $@" >&2\n  exit 2\n'
    elif other_calls == "log":
        other = '  echo "$@" >> "$(dirname "$0")/../gh-calls.log"\n  exit 0\n'
    else:
        msg = f"other_calls must be 'reject' or 'log', not {other_calls!r}"
        raise ValueError(msg)
    return write_bin_stub(
        tmp_path,
        "gh",
        "#!/bin/sh\n"
        f"{_recording_prelude()}"
        'if [ "$1 $2" != "issue list" ]; then\n'
        f"{other}"
        "fi\n"
        f"{_capture_option('--app', 'app_filter')}"
        f"{_capture_option('--jq', 'jq_filter')}"
        'if [ "$app_filter" != "github-actions" ]; then\n'
        '  echo "missing --app github-actions filter" >&2\n'
        "  exit 2\n"
        "fi\n"
        'if [ -z "$jq_filter" ]; then\n'
        '  echo "missing --jq filter" >&2\n'
        "  exit 2\n"
        "fi\n"
        "/usr/bin/jq "
        f"'map(select(.author.login == \"{author}\"))' "
        "<<'GH_LIST_EOF' | /usr/bin/jq -r \"$jq_filter\"\n"
        f"{list_json}\nGH_LIST_EOF\n",
    )


@dataclass(frozen=True, slots=True)
class GhReply:
    """One scripted outcome: exit code plus stdout and stderr text."""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


class RecordingShim:
    """An executable *name* in ``tmp_path/bin`` that records argv and replies.

    *responses* maps an argv prefix (the space-joined leading args, e.g.
    ``"agents --json"``) to its :class:`GhReply`; the longest matching prefix
    wins and anything unmatched gets *default*. Calls are read back with
    :attr:`calls`. Run it by bare name with :meth:`env` as the child env.
    """

    def __init__(
        self,
        tmp_path: Path,
        name: str,
        *,
        responses: Mapping[str, GhReply] | None = None,
        default: GhReply | None = None,
    ) -> None:
        self.name = name
        self.calls_file = f"{name}.calls"
        replies = dict(responses or {})
        for key in replies:
            if _UNSAFE_KEY_CHARS & set(key):
                msg = f"response key {key!r} carries a shell metacharacter"
                raise ValueError(msg)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(exist_ok=True)
        # Longest prefix first, so a specific key beats its own prefix.
        ordered = sorted(replies.items(), key=lambda item: -len(item[0]))
        arms: list[str] = []
        for index, (key, reply) in enumerate(ordered):
            arms.append(self._arm(bin_dir, f'"{key}"*', f"r{index}", reply))
        arms.append(self._arm(bin_dir, "*", "default", default or GhReply()))
        lines = [
            "#!/bin/sh",
            'DIR=$(dirname "$0")',
            *(line.format(calls=self.calls_file) for line in _RECORD_ARGV_LINES),
            'case "$*" in',
            *arms,
            "esac",
        ]
        self.bin_dir = write_bin_stub(tmp_path, name, "\n".join(lines) + "\n")
        self.path = self.bin_dir / name

    def _arm(self, bin_dir: Path, pattern: str, tag: str, reply: GhReply) -> str:
        stem = f"{self.name}.{tag}"
        (bin_dir / f"{stem}.out").write_text(reply.stdout, encoding="utf-8")
        (bin_dir / f"{stem}.err").write_text(reply.stderr, encoding="utf-8")
        return (
            f'  {pattern}) cat "$DIR/{stem}.out"; cat "$DIR/{stem}.err" >&2;'
            f" exit {reply.returncode};;"
        )

    @property
    def calls(self) -> list[list[str]]:
        """Every argv the shim was launched with, in call order."""
        return read_calls(self.bin_dir, self.calls_file)

    def env(
        self, base: Mapping[str, str] | None = None, **extra: str
    ) -> dict[str, str]:
        """*base* (default: empty) with the shim's dir leading ``PATH``."""
        merged = dict(base or {})
        merged.update(shim_env(self.bin_dir, **extra))
        return merged


def fake_claude_cli(
    tmp_path: Path,
    *,
    agents_json: str = "[]",
    version: str = "2.1.0 (Claude Code)",
    default: GhReply | None = None,
) -> RecordingShim:
    """A ``claude`` shim for the one-shot calls (``stop``, ``attach``, ...).

    ``agents --json`` prints *agents_json*; ``--version`` prints *version*;
    ``stop``, ``attach`` and ``respawn`` exit 0. The long-running ``claude --bg``
    daemon is faked in-process by ``FakeNativeDaemonClient`` instead.
    """
    return RecordingShim(
        tmp_path,
        "claude",
        responses={
            "agents --json": GhReply(stdout=agents_json),
            "--version": GhReply(stdout=f"{version}\n"),
            "stop": GhReply(),
            "attach": GhReply(),
            "respawn": GhReply(),
        },
        default=default,
    )


def fake_opencode_cli(
    tmp_path: Path,
    *,
    help_text: str = "opencode run [message..]\n",
    events: Sequence[str] = (),
    run_exit: int = 0,
) -> RecordingShim:
    """An ``opencode`` shim: ``run --help`` prints *help_text*, ``run`` the events.

    *events* are the JSON lines ``opencode run --format json`` streams.
    """
    stream = "".join(f"{event}\n" for event in events)
    return RecordingShim(
        tmp_path,
        "opencode",
        responses={
            "run --help": GhReply(stdout=help_text),
            "run": GhReply(returncode=run_exit, stdout=stream),
        },
    )


def fake_uv_cli(
    tmp_path: Path,
    *,
    default: GhReply | None = None,
    responses: Mapping[str, GhReply] | None = None,
) -> RecordingShim:
    """A ``uv`` shim that records argv and replies per *responses*, else *default*.

    *responses* maps an argv prefix (``"run mypy --no-pretty"``) to its reply,
    as :class:`RecordingShim` does; unmatched calls exit per *default* (0).
    """
    return RecordingShim(tmp_path, "uv", responses=responses, default=default)


#: The ``$PWD`` pattern :func:`stub_uv_by_cwd` treats as codex IMPL's gate worktree.
GATE_WORKTREE_GLOB = "*/cw-gate-wt-impl-*"


def _uv_reply_arm(fake_bin: Path, tag: str, reply: GhReply, touch: str | None) -> str:
    (fake_bin / f"uv.{tag}.out").write_text(reply.stdout, encoding="utf-8")
    (fake_bin / f"uv.{tag}.err").write_text(reply.stderr, encoding="utf-8")
    touch_line = f': > "{touch}"; ' if touch is not None else ""
    return (
        f'{touch_line}cat "$DIR/uv.{tag}.out"; cat "$DIR/uv.{tag}.err" >&2;'
        f" exit {reply.returncode}"
    )


def stub_uv_by_cwd(
    tmp_path: Path,
    *,
    in_gate_worktree: GhReply,
    elsewhere: GhReply | None = None,
    touch_in_gate_worktree: str | None = None,
) -> Path:
    """A recording ``uv`` shim whose reply depends on its working directory.

    Inside a codex IMPL gate worktree (``$PWD`` matching
    :data:`GATE_WORKTREE_GLOB`) it replies *in_gate_worktree* (first creating
    *touch_in_gate_worktree*, a path relative to ``$PWD``, when given); anywhere
    else *elsewhere* (exit 0). Argv is logged to ``uv.calls`` beside it (read
    with :func:`read_calls`). Returns the bin dir.
    """
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    lines = [
        "#!/bin/sh",
        'DIR=$(dirname "$0")',
        *(line.format(calls="uv.calls") for line in _RECORD_ARGV_LINES),
        'case "$PWD" in',
        f"  {GATE_WORKTREE_GLOB}) "
        + _uv_reply_arm(fake_bin, "gate", in_gate_worktree, touch_in_gate_worktree)
        + ";;",
        "  *) " + _uv_reply_arm(fake_bin, "other", elsewhere or GhReply(), None) + ";;",
        "esac",
    ]
    return write_bin_stub(tmp_path, "uv", "\n".join(lines) + "\n")


def fake_pre_commit_cli(
    tmp_path: Path, *, default: GhReply | None = None
) -> RecordingShim:
    """A ``pre-commit`` shim that records argv and exits per *default* (0)."""
    return RecordingShim(tmp_path, "pre-commit", default=default)


# --- In-process gh fakes -------------------------------------------------------

#: Base URL :class:`FakeGh` mints issue URLs under.
FAKE_ISSUE_URL_BASE = "https://github.com/owner/repo/issues/"

#: First issue number :class:`FakeGh` hands out.
_FIRST_FAKE_NUMBER = 100


class FakeGh:
    """Test double for ``cw.sprint``'s ``GhSurface`` and the ``DebtTracker`` seam.

    Records call order (title-qualified for ``create_issue``, number-qualified
    for the milestone-scoped lookups) and every issue body created or updated,
    so tests can assert on both call sequencing and content without a real
    ``gh`` binary.

    ``existing`` seeds titles already filed under the milestone (idempotent
    re-entry); ``milestone_exists`` is deliberately decoupled from it so a
    milestone that already exists but has zero issues filed yet (R6) can be
    modeled distinctly from "milestone + all issues already exist".

    The debt calls (#3041) read and write ``open_issues`` (number to body, the
    open ``review-debt`` issues ``list_open_issues_by_label`` returns),
    ``bodies`` and ``comments``. Each ``fail_*`` switch yields a typed failure.
    ``on_call`` runs before every call, so a test can advance a fake clock.

    The close-sweep calls (#3044): ``pr_states`` maps a PR URL to its raw
    state (a missing URL reads as None, unknown); ``issue_states`` maps an
    issue number to its state (missing reads as ``OPEN``); ``fail_issue_state``
    holds ticket ids whose state read fails. ``fail_close`` is a queue of
    failures popped one per ``close_issue`` call; ``closed`` records every
    successful (number, comment, reason). A successful close drops the issue
    from ``open_issues`` and marks it ``CLOSED``.
    """

    def __init__(
        self,
        *,
        existing: dict[str, int] | None = None,
        milestone_exists: bool = False,
    ) -> None:
        self.existing: dict[str, int] = dict(existing or {})
        self.milestone_exists = milestone_exists
        self.milestone_number = 1
        self.calls: list[str] = []
        self.bodies: dict[int, str] = {}
        self.issue_labels: dict[str, list[str]] = {}
        self.fail_find_milestone = False
        self.fail_create_milestone = False
        self.fail_milestone_issue_titles = False
        self.fail_create_issue: set[str] = set()
        self.fail_update_issue_body_at: set[int] = set()
        self._update_issue_body_calls = 0
        self._next_number = _FIRST_FAKE_NUMBER
        # Debt-filing state (#3041).
        self.open_issues: dict[int, str] = {}
        self.comments: dict[str, list[str]] = {}
        self.labels_ensured: list[tuple[str, str, str]] = []
        self.timeouts: list[tuple[str, int | None]] = []
        self.lock_snapshots: list[tuple[HeldLock, ...]] = []
        self.fail_create_kind: GhFailure | None = None
        self.fail_ensure_label: GhFailure | None = None
        self.fail_list: GhFailure | None = None
        self.list_truncated = False
        self.fail_fetch_body: set[str] = set()
        self.fail_post_comment: set[str] = set()
        self.on_call: Callable[[str], None] | None = None
        # Close-sweep state (#3044).
        self.pr_states: dict[str, str | None] = {}
        self.issue_states: dict[int, str] = {}
        self.fail_issue_state: set[str] = set()
        self.fail_close: list[GhFailure] = []
        self.closed: list[tuple[int, str, str]] = []

    def _record(self, name: str, timeout: int | None = None) -> None:
        self.lock_snapshots.append(held_locks())
        self.timeouts.append((name, timeout))
        if self.on_call is not None:
            self.on_call(name)

    def find_milestone(self, title: str) -> tuple[int | None, bool]:
        self.calls.append(f"find_milestone:{title}")
        if self.fail_find_milestone:
            return None, False
        if self.milestone_exists:
            return self.milestone_number, True
        return None, True

    def create_milestone(self, title: str) -> int | None:
        self.calls.append(f"create_milestone:{title}")
        if self.fail_create_milestone:
            return None
        return self.milestone_number

    def milestone_issue_titles(
        self, milestone: int
    ) -> tuple[dict[str, int] | None, bool]:
        self.calls.append(f"milestone_issue_titles:{milestone}")
        if self.fail_milestone_issue_titles:
            return None, False
        return dict(self.existing), True

    def create_issue(
        self,
        title: str,
        body: str,
        *,
        labels: list[str],
        milestone: int | None = None,
        timeout: int | None = None,
    ) -> IssueCreateResult:
        del milestone
        self.calls.append(f"create_issue:{title}")
        self._record("create_issue", timeout)
        if title in self.fail_create_issue:
            return IssueCreateResult(None, None, GhFailure.OTHER, "create failed")
        if self.fail_create_kind is not None:
            detail = f"{self.fail_create_kind.value} failure"
            return IssueCreateResult(None, None, self.fail_create_kind, detail)
        number = self._next_number
        self._next_number += 1
        self.existing[title] = number
        self.bodies[number] = body
        self.open_issues[number] = body
        self.issue_labels[title] = labels
        return IssueCreateResult(number, f"{FAKE_ISSUE_URL_BASE}{number}", None, "")

    def update_issue_body(
        self, number: int, body: str, *, timeout: int | None = None
    ) -> bool:
        self.calls.append(f"update_issue_body:{number}")
        self._record("update_issue_body", timeout)
        call_index = self._update_issue_body_calls
        self._update_issue_body_calls += 1
        if call_index in self.fail_update_issue_body_at:
            return False
        self.bodies[number] = body
        if number in self.open_issues:
            self.open_issues[number] = body
        return True

    def ensure_label(
        self,
        name: str,
        color: str,
        description: str,
        *,
        timeout: int | None = None,
    ) -> GhFailure | None:
        self.calls.append(f"ensure_label:{name}")
        self._record("ensure_label", timeout)
        if self.fail_ensure_label is not None:
            return self.fail_ensure_label
        self.labels_ensured.append((name, color, description))
        return None

    def list_open_issues_by_label(
        self, label: str, *, timeout: int | None = None
    ) -> LabelledIssuesLookup:
        self.calls.append(f"list_open_issues_by_label:{label}")
        self._record("list_open_issues_by_label", timeout)
        if self.fail_list is not None:
            return LabelledIssuesLookup((), self.fail_list, "list failed", False)
        issues = tuple(
            LabelledIssue(number, body)
            for number, body in sorted(self.open_issues.items())
        )
        return LabelledIssuesLookup(issues, None, "", self.list_truncated)

    def fetch_issue_body(
        self, ticket_id: str, *, timeout: int | None = None
    ) -> str | None:
        self.calls.append(f"fetch_issue_body:{ticket_id}")
        self._record("fetch_issue_body", timeout)
        if ticket_id in self.fail_fetch_body:
            return None
        return self.bodies.get(int(ticket_id))

    def post_issue_comment(
        self, ticket_id: str, body: str, *, timeout: int | None = None
    ) -> bool:
        self.calls.append(f"post_issue_comment:{ticket_id}")
        self._record("post_issue_comment", timeout)
        if ticket_id in self.fail_post_comment:
            return False
        self.comments.setdefault(ticket_id, []).append(body)
        return True

    def fetch_issue_state(
        self, ticket_id: str, *, timeout: int | None = None
    ) -> str | None:
        self.calls.append(f"fetch_issue_state:{ticket_id}")
        self._record("fetch_issue_state", timeout)
        if ticket_id in self.fail_issue_state:
            return None
        return self.issue_states.get(int(ticket_id), "OPEN")

    def fetch_pr_state(self, pr_url: str, *, timeout: int | None = None) -> str | None:
        self.calls.append(f"fetch_pr_state:{pr_url}")
        self._record("fetch_pr_state", timeout)
        return self.pr_states.get(pr_url)

    def close_issue(
        self, number: int, comment: str, *, reason: str, timeout: int | None = None
    ) -> GhFailure | None:
        self.calls.append(f"close_issue:{number}")
        self._record("close_issue", timeout)
        if self.fail_close:
            return self.fail_close.pop(0)
        self.closed.append((number, comment, reason))
        self.open_issues.pop(number, None)
        self.issue_states[number] = "CLOSED"
        return None


class FakePostCommentGh:
    """``cw.tracker_post`` posting fake: posts land in a thread the read-back fetches.

    The n-th post's URL is ``f"{url_base}{n}"`` and its id ``IC_<n>``.
    ``results`` queues raw
    ``post`` outcomes that replace the default success; ``tamper`` makes the
    stored body differ from what was posted.
    """

    def __init__(self, url_base: str) -> None:
        self.url_base = url_base
        self.posts: list[tuple[str, str, Path | None]] = []
        self.thread: list[dict[str, object]] = []
        self.visibility: str | None = "PUBLIC"
        self.visibility_calls = 0
        self.visibility_cwds: list[Path | None] = []
        self.fetch_cwds: list[Path | None] = []
        self.results: list[subprocess.CompletedProcess[bytes] | None] = []
        self.tamper = False

    def post(
        self, ticket_id: str, body: str, *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[bytes] | None:
        self.posts.append((ticket_id, body, cwd))
        if self.results:
            return self.results.pop(0)
        url = f"{self.url_base}{len(self.posts)}"
        stored = agent_marked_body(body + (" edited" if self.tamper else ""))
        self.thread.append({"id": f"IC_{len(self.posts)}", "url": url, "body": stored})
        return subprocess.CompletedProcess(["gh"], 0, url.encode() + b"\n", b"")

    def fetch(
        self, _ticket_id: str, _timeout: int, *, cwd: Path | None = None
    ) -> list[dict[str, object]]:
        self.fetch_cwds.append(cwd)
        return list(self.thread)

    def fetch_visibility(self, *, timeout: int, cwd: Path | None) -> str | None:
        del timeout
        self.visibility_cwds.append(cwd)
        self.visibility_calls += 1
        return self.visibility


@functools.cache
def _prep_pr_finalize_run() -> Callable[..., subprocess.CompletedProcess[str]]:
    """The real ``run`` of a private, never-patched copy of the finalize script."""
    spec = importlib.util.spec_from_file_location(
        "_tool_fakes_prep_pr_finalize", _PREP_PR_FINALIZE
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # ``dataclass`` resolves the defining module through ``sys.modules``.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    real_run: Callable[..., subprocess.CompletedProcess[str]] = module.run
    return real_run


class ReadyGh:
    """In-process ``prep_pr_finalize.run`` stub: scripted ``isDraft`` reads.

    ``gh pr ready`` returns *ready_rc* / *ready_stderr*; every other ``gh``
    call pops the next entry of *drafts* (``None`` is an HTTP 502). A non-gh
    command is handed to *real_run*, by default the script's own real ``run``
    (so ``git`` keeps the script's ``GIT_*`` strip).
    """

    def __init__(
        self,
        drafts: list[bool | None],
        *,
        ready_rc: int = 0,
        ready_stderr: str = "",
        view_stdout: str | None = None,
        real_run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.drafts = drafts
        self.ready_rc = ready_rc
        self.ready_stderr = ready_stderr
        self.view_stdout = view_stdout
        self.real_run = real_run
        self.calls: list[list[str]] = []
        self.cwds: list[Path | None] = []

    def __call__(
        self,
        cmd: list[str],
        check: bool = False,
        capture: bool = True,
        *,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:1] != ["gh"]:
            real_run = self.real_run or _prep_pr_finalize_run()
            return real_run(cmd, check, capture, cwd=cwd)
        self.calls.append(list(cmd))
        self.cwds.append(cwd)
        if cmd[:3] == ["gh", "pr", "ready"]:
            return subprocess.CompletedProcess(
                cmd, self.ready_rc, "", self.ready_stderr
            )
        draft = self.drafts.pop(0)
        if draft is None:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
        stdout = self.view_stdout or json.dumps({"isDraft": draft})
        return subprocess.CompletedProcess(cmd, 0, stdout, "")


@dataclass
class FakeGhComment:
    """``cw.gh._sp.run`` recorder for ``gh issue comment`` (no subprocess).

    ``calls`` holds each argv; ``bodies`` the stdin body of each call at the
    same index (``post_issue_comment`` sends ``--body-file -`` bytes on stdin).
    """

    bodies: list[str] = field(default_factory=list)
    calls: list[list[str]] = field(default_factory=list)

    def __call__(
        self, argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(argv)
        stdin = kwargs.get("input")
        self.bodies.append(stdin.decode("utf-8") if isinstance(stdin, bytes) else "")
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeGhComment:
        """Patch ``cw.gh._sp.run`` with this recorder; return it."""
        monkeypatch.setattr("cw.gh._sp.run", self)
        return self


# What an installed but unauthenticated ``gh`` prints and exits with -- the CI
# runner's condition: gh is preinstalled there and no token reaches the tests.
GH_UNAUTHENTICATED = GhReply(
    4,
    "",
    "To get started with GitHub CLI, please run:  gh auth login\n"
    "Alternatively, populate the GH_TOKEN environment variable with a GitHub API "
    "authentication token.\n",
)


def _is_gh(argv: object) -> bool:
    return isinstance(argv, (list, tuple)) and bool(argv) and argv[0] == "gh"


@dataclass
class GhCall:
    """One ``gh`` launch as :class:`FakeGhCli` saw it (``records``)."""

    argv: list[str]
    cwd: Path | None
    timeout: object
    stdin: bytes | None
    body_file: str | None


@dataclass
class _ScriptedReply:
    prefix: tuple[str, ...]
    reply: GhReply
    raises: BaseException | None


class FakeGhCli:
    """A scripted ``subprocess.run`` for ``gh`` that passes everything else through.

    Script outcomes with :meth:`reply` (argv prefix after ``gh``). A ``gh``
    launch is recorded in :attr:`calls` (argv only) and :attr:`records` (argv
    plus cwd, timeout, stdin and ``--body-file`` text), and each is answered by
    the longest matching prefix; on a tie the most recently scripted wins, so a
    test can override a default. :attr:`lock_snapshots` holds the
    ``cw._lock_guard.held_locks()`` seen at every launch. Any other launch goes
    to the real ``subprocess.run``. Output is ``str`` when the caller asked for
    text, ``bytes`` otherwise.

    With *stub_root*, a ``gh`` whose binary resolves inside that directory (a
    test's own ``stub_gh`` shim on the child's ``PATH``) runs for real instead.
    """

    def __init__(
        self, *, default: GhReply | None = None, stub_root: Path | None = None
    ) -> None:
        self.default = default or GhReply(1, "", "FakeGhCli: unscripted gh call")
        self.stub_root = stub_root
        self.calls: list[list[str]] = []
        self.records: list[GhCall] = []
        self.lock_snapshots: list[tuple[HeldLock, ...]] = []
        self._replies: list[_ScriptedReply] = []

    def _runs_a_stub(self, argv: Sequence[str], kwargs: Mapping[str, object]) -> bool:
        return _resolves_inside(argv, self.stub_root, kwargs, "gh")

    def reply(
        self,
        *prefix: str,
        returncode: int = 0,
        stdout: str = "",
        stderr: str = "",
        raises: BaseException | None = None,
    ) -> FakeGhCli:
        """Answer ``gh <prefix...>`` with the given outcome; chainable.

        *raises* makes the matching launch raise instead (a timeout or ``OSError``).
        A leading ``"gh"`` in *prefix* is accepted and dropped, so a prefix may
        name the whole command (``reply("gh", "issue", "create")``).
        """
        if prefix[:1] == ("gh",):
            prefix = prefix[1:]
        self._replies.append(
            _ScriptedReply(prefix, GhReply(returncode, stdout, stderr), raises)
        )
        return self

    def argvs(self) -> list[list[str]]:
        """Every recorded ``gh`` argv, in call order."""
        return [list(record.argv) for record in self.records]

    def _match(self, args: Sequence[str]) -> _ScriptedReply | None:
        best: _ScriptedReply | None = None
        for scripted in self._replies:
            if tuple(args[: len(scripted.prefix)]) == scripted.prefix and (
                best is None or len(scripted.prefix) >= len(best.prefix)
            ):
                best = scripted
        return best

    def _record(self, argv: Sequence[str], kwargs: Mapping[str, object]) -> None:
        self.lock_snapshots.append(held_locks())
        self.calls.append(list(argv))
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("input")
        body_file = None
        if "--body-file" in argv:
            target = argv[list(argv).index("--body-file") + 1]
            if target != "-":
                body_file = Path(target).read_text(encoding="utf-8")
        self.records.append(
            GhCall(
                list(argv),
                Path(str(cwd)) if cwd is not None else None,
                kwargs.get("timeout"),
                stdin if isinstance(stdin, bytes) else None,
                body_file,
            )
        )

    def __call__(
        self, argv: Sequence[str], *args: object, **kwargs: object
    ) -> _Completed:
        if not _is_gh(argv) or self._runs_a_stub(argv, kwargs):
            return _REAL_RUN(argv, *args, **kwargs)
        self._record(argv, kwargs)
        scripted = self._match(list(argv[1:]))
        if scripted is not None and scripted.raises is not None:
            raise scripted.raises
        reply = self.default if scripted is None else scripted.reply
        if (
            kwargs.get("text")
            or kwargs.get("universal_newlines")
            or kwargs.get("encoding")
        ):
            return subprocess.CompletedProcess(
                list(argv), reply.returncode, reply.stdout, reply.stderr
            )
        return subprocess.CompletedProcess(
            list(argv),
            reply.returncode,
            reply.stdout.encode(),
            reply.stderr.encode(),
        )

    def install(
        self, monkeypatch: pytest.MonkeyPatch, target: str = "subprocess.run"
    ) -> FakeGhCli:
        """Patch *target* (dotted path) with this fake; return it."""
        monkeypatch.setattr(target, self)
        return self


class StatefulGhCli(FakeGhCli):
    """A :class:`FakeGhCli` that remembers one issue thread and a PR list.

    ``issue view --json comments`` returns :attr:`thread`, ``issue comment``
    appends to it, ``pr list --head`` filters :attr:`prs` by ``headRefName`` and
    ``pr view <url>`` returns that PR. ``pr checks`` returns :attr:`checks`, by
    default a captured list of green required checks. A scripted :meth:`reply`
    wins over the state, so a test can make one call fail.
    """

    REPO_URL = "https://github.com/acme/repo"
    GREEN_CHECKS = Path(__file__).with_name("fixtures") / (
        "gh_pr_checks_required_2986_green.json"
    )

    def __init__(self) -> None:
        super().__init__()
        self.thread: list[dict[str, object]] = []
        self.prs: list[dict[str, object]] = []
        self.checks = GhReply(0, self.GREEN_CHECKS.read_text(encoding="utf-8"), "")

    def add_pr(self, number: int, branch: str, head: str, state: str = "OPEN") -> str:
        """Add an unarmed PR into ``main``, newest first; return its URL."""
        url = f"{self.REPO_URL}/pull/{number}"
        self.prs.insert(
            0,
            {
                "number": number,
                "url": url,
                "state": state,
                "mergedAt": None,
                "headRefName": branch,
                "headRefOid": head,
                "baseRefName": "main",
                "autoMergeRequest": None,
            },
        )
        return url

    def _post(self) -> str:
        body = (self.records[-1].stdin or b"").decode()
        url = f"{self.REPO_URL}/issues/1#issuecomment-{len(self.thread) + 1}"
        self.thread.append({"url": url, "body": body})
        return url

    def _match(self, args: Sequence[str]) -> _ScriptedReply | None:
        scripted = super()._match(args)
        if scripted is not None:
            return scripted
        verb = tuple(args[:2])
        stdout: str | None = None
        if verb == ("pr", "checks"):
            return _ScriptedReply(verb, self.checks, None)
        if verb == ("issue", "view"):
            stdout = json.dumps({"comments": self.thread})
        elif verb == ("issue", "comment"):
            stdout = self._post()
        elif verb == ("pr", "list"):
            head = args[list(args).index("--head") + 1]
            stdout = json.dumps([p for p in self.prs if p["headRefName"] == head])
        elif verb == ("pr", "view"):
            stdout = json.dumps(next(p for p in self.prs if p["url"] == args[2]))
        if stdout is None:
            return None
        return _ScriptedReply(verb, GhReply(0, stdout, ""), None)


class FinalizeGhCli(FakeGhCli):
    """A :class:`FakeGhCli` that remembers the PR body cw wrote (#4604).

    ``pr view <url> --json body,headRefOid`` answers with the body of the last
    successful ``gh pr create`` or ``gh pr edit``, or with *body* before either,
    so a run reads back its own placeholder. A scripted :meth:`reply` wins over
    the state, as in :class:`StatefulGhCli`.
    """

    def __init__(self, *, body: str, head: str) -> None:
        super().__init__()
        self.body = body
        self.head = head

    def _match(self, args: Sequence[str]) -> _ScriptedReply | None:
        scripted = super()._match(args)
        verb = tuple(args[:2])
        if scripted is None:
            if verb != ("pr", "view") or args[-1] != "body,headRefOid":
                return None
            stdout = json.dumps({"body": self.body, "headRefOid": self.head})
            return _ScriptedReply(verb, GhReply(0, stdout, ""), None)
        written = self.records[-1].body_file
        if (
            verb in {("pr", "create"), ("pr", "edit")}
            and written is not None
            and scripted.raises is None
            and scripted.reply.returncode == 0
        ):
            self.body = written
        return scripted


class AbsentToolCli:
    """A ``subprocess.run`` on which the named tools are not installed.

    A launch of one of *names* raises ``FileNotFoundError(ENOENT)`` -- what CI
    raises for ``claude``, ``codex`` and ``opencode``, none of which its runner
    has -- and is recorded in :attr:`calls`; unless the binary resolves inside
    *stub_root* (a test's own shim), which runs. Everything else is handed to
    the ``subprocess.run`` that was installed before this one.
    """

    def __init__(
        self, names: Collection[str], *, stub_root: Path | None = None
    ) -> None:
        self.names = frozenset(names)
        self.stub_root = stub_root
        self.calls: list[list[str]] = []
        self._next: Callable[..., _Completed] = subprocess.run

    def __call__(self, argv: object, *args: object, **kwargs: object) -> _Completed:
        name = _absent_name(argv, self.names)
        if name is None or _resolves_inside(argv, self.stub_root, kwargs, name):
            return self._next(argv, *args, **kwargs)
        self.calls.append(
            [str(arg) for arg in argv]
            if isinstance(argv, (list, tuple))
            else [str(argv)]
        )
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> AbsentToolCli:
        """Chain onto the current ``subprocess.run``; return this fake."""
        self._next = subprocess.run
        monkeypatch.setattr(subprocess, "run", self)
        return self


def _absent_name(argv: object, names: frozenset[str]) -> str | None:
    if not isinstance(argv, (list, tuple)) or not argv:
        return None
    first = argv[0]
    return first if isinstance(first, str) and first in names else None


def _resolves_inside(
    argv: object, root: Path | None, kwargs: Mapping[str, object], name: str
) -> bool:
    if root is None:
        return False
    env = kwargs.get("env")
    return (
        blocked_binary(
            argv,
            {name},
            root=root,
            env=env if isinstance(env, Mapping) else None,
            cwd=kwargs.get("cwd"),
        )
        is None
    )


def restore_real_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the suite's ``subprocess.run`` tool defaults for one test.

    For tests of the launch guard itself, which need a launch to reach
    ``Popen`` (and so the guard) rather than be answered by a default fake.
    """
    monkeypatch.setattr(subprocess, "run", _REAL_RUN)


# --- gh --------------------------------------------------------------------------


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGhCli:
    """A fresh ``FakeGhCli`` installed on ``subprocess.run`` for this test."""
    return FakeGhCli().install(monkeypatch)


# --- codex ---------------------------------------------------------------------


@pytest.fixture
def fake_codex_job_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[FakeFireAndForgetRunner]:
    """Swap CodexExecutor's detached ``cw codex run`` launcher for a fake.

    Keeps a dispatch-driven codex spawn from launching a real ``cw`` child
    (which would resolve the real, not the test's, state dirs).
    """
    runner = FakeFireAndForgetRunner()
    monkeypatch.setattr("cw.executor.codex.RealCodexJobRunner", lambda: runner)
    yield runner
    for proc in runner.procs:
        with contextlib.suppress(OSError):
            proc.kill()
            proc.wait()


# --- scripted codex runner -----------------------------------------------------

#: What a :class:`ScriptedCodexRunner` rule matches on: ``(argv, stdin)``.
CodexMatcher = Callable[[list[str], str | None], bool]


@dataclass(frozen=True)
class WritingReply:
    """A reply that writes *files* (worktree-relative path to text), then answers.

    How a scripted turn edits the worktree, as a codex PLAN turn edits its draft
    (#4601). A path under ``.cw/`` is the usual case; parents are created.
    """

    files: Mapping[str, str]
    result: CodexRunResult

    @property
    def output_file_content(self) -> str | None:
        """The ``-o`` document, as a plain result has it."""
        return self.result.output_file_content

    def play(self, worktree: Path) -> CodexRunResult:
        """Write the files under *worktree* and hand back the result."""
        for name, text in self.files.items():
            path = worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return self.result


#: What a call is answered with: a result, or one that first writes files.
CodexAnswer = CodexRunResult | WritingReply
#: A rule's reply: a fixed answer, or one computed from ``(argv, stdin)``.
CodexReply = Callable[[list[str], str | None], CodexAnswer] | CodexAnswer


def stdin_contains(*fragments: str) -> CodexMatcher:
    """A matcher true when every fragment occurs in the call's stdin."""

    def _match(_argv: list[str], stdin: str | None) -> bool:
        return stdin is not None and all(fragment in stdin for fragment in fragments)

    return _match


def any_call(_argv: list[str], _stdin: str | None) -> bool:
    """A matcher true for every call."""
    return True


@dataclass
class _CodexRule:
    matcher: CodexMatcher
    reply: CodexReply
    remaining: int | None


class ScriptedCodexRunner:
    """A ``CodexRunner`` that answers each call from an ordered list of rules.

    A rule is ``(matcher over (argv, stdin)) -> reply``; the first rule whose
    matcher accepts a call answers it, and a rule added with ``times=N`` is
    spent after N answers (``None``: unlimited). A call no rule answers raises
    ``AssertionError`` naming it, so a test never passes on an unplanned call.

    Records every call in ``calls``. A result's ``output_file_content`` is
    handed back as-is, which is what the real runner reads from the ``-o`` file.
    A :class:`WritingReply` writes its files under the call's worktree first. A
    reply may also be a callable, which is how a test makes a call do anything else.
    """

    def __init__(self) -> None:
        self._rules: list[_CodexRule] = []
        self.calls: list[dict[str, object]] = []

    def add(
        self, matcher: CodexMatcher, reply: CodexReply, *, times: int | None = None
    ) -> ScriptedCodexRunner:
        """Append a rule; returns ``self`` so rules chain."""
        self._rules.append(_CodexRule(matcher, reply, times))
        return self

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": worktree,
                "timeout": timeout_seconds,
                "stdin": stdin,
            }
        )
        for rule in self._rules:
            if rule.remaining == 0 or not rule.matcher(argv, stdin):
                continue
            if rule.remaining is not None:
                rule.remaining -= 1
            answer = (
                rule.reply
                if isinstance(rule.reply, (CodexRunResult, WritingReply))
                else rule.reply(argv, stdin)
            )
            if isinstance(answer, WritingReply):
                return answer.play(worktree)
            return answer
        msg = f"ScriptedCodexRunner: no rule answers argv={argv!r}"
        raise AssertionError(msg)


def marked_parts(*bodies: str) -> tuple[str, ...]:
    """The tracker-IO turn's emitted parts: each body plus the agent marker."""
    return tuple(agent_marked_body(body) for body in bodies)


def tracker_io_refresh_result(
    *,
    title: str = "Refreshed title",
    body: str = "Refreshed body",
    ticket_url: str | None = None,
    comments: Sequence[Mapping[str, Any]] = (),
    mutate: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """A strict-schema refresh turn result: the BARE ticket snapshot document.

    Top-level keys are exactly ``ticket_url``, ``title``, ``body`` and
    ``comments``; no envelope, status or ticket-id echo. Each comment dict gets
    a default for every one of the six keys the caller omits except ``id``.
    *mutate* edits the document before it is serialised, to build a failing case.
    """
    doc: dict[str, Any] = {
        "ticket_url": ticket_url,
        "title": title,
        "body": body,
        "comments": [
            {
                "author_id": "op-1",
                "author": "Operator",
                "created_at": "2026-11-01T00:00:00Z",
                "body": "a comment",
                "minimized": False,
                **comment,
            }
            for comment in comments
        ],
    }
    if mutate is not None:
        mutate(doc)
    return json.dumps(doc)


def tracker_io_turn_result(
    ticket_id: str,
    parts: Sequence[str],
    *,
    status: str = "ok",
    detail: str = "",
    mutate: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """A strict-schema tracker-IO turn result that verifies against *parts*.

    Part ``i`` gets comment id ``cmt-<i>``, a Linear-shaped URL naming
    *ticket_id* and that id, and read-back windows taken verbatim from the
    marked part (the first and last ``READBACK_WINDOW`` characters). *mutate*
    edits the document before it is serialised, to build a failing case.
    """
    window = READBACK_WINDOW
    doc: dict[str, Any] = {
        "status": status,
        "detail": detail,
        "ticket_id": ticket_id,
        "parts": [
            {
                "index": index,
                "comment_id": f"cmt-{index}",
                "url": (
                    f"https://linear.app/acme/issue/{ticket_id}/x#comment-cmt-{index}"
                ),
                "readback_head": part[:window],
                "readback_tail": part[-window:],
            }
            for index, part in enumerate(parts, start=1)
        ],
    }
    if mutate is not None:
        mutate(doc)
    return json.dumps(doc)


# --- codex PLAN executor fakes (#3060) ------------------------------------------


def plan_sentinel(*, tier: str = "small", **overrides: object) -> str:
    """A framed plan-stage ``AUTO_DEV_RESULT`` block for the codex PLAN turn.

    The defaults are a valid small ``stage_complete``; *tier* sets
    ``scope.tier`` and *overrides* replace top-level keys.
    """
    payload: dict[str, object] = {
        "schema_version": 4,
        "ticket_id": "T-1",
        "status": "stage_complete",
        "stage_reached": "stage1_plan",
        "scope": {
            "tier": tier,
            "files": 3,
            "lines_estimate": 120,
            "lines_actual": None,
            "forbidden_touched": False,
        },
        "plan_source": "generated",
        "branch": None,
        "worktree_path": "/model/claimed/path",
        "fork_point_sha": None,
        "commits": [],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "ambiguities": [],
        "blocker": None,
        "prior_pr_warnings": [],
        "next_actions": [],
        "plan_draft_fingerprint": None,
    }
    payload.update(overrides)
    return f"<<<AUTO_DEV_RESULT\n{json.dumps(payload, indent=2)}\nAUTO_DEV_RESULT>>>"


_PLAN_DRAFT_FILE = ".cw/plan-draft.md"
_PLAN_QUESTIONS_FILE = ".cw/plan-questions.json"


def _sentinel_questions(sentinel: str) -> dict[str, object]:
    """The questions file that matches the framed *sentinel*."""
    lines = sentinel.strip().splitlines()
    try:
        payload = json.loads("\n".join(lines[1:-1]))
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return {key: payload.get(key) or [] for key in ("ambiguities", "premises")}


def plan_turn_result(
    plan_markdown: str | None,
    sentinel: str,
    *,
    returncode: int = 0,
    stderr: str = "",
    settlements: Sequence[Mapping[str, str]] = (),
    posted_comment_ids: Sequence[str] = (),
    post_failure_reason: str | None = None,
    questions: Mapping[str, object] | str | None = None,
) -> WritingReply:
    """A PLAN scan turn: it writes the draft and the questions file, then answers.

    ``None`` for *plan_markdown* leaves the draft alone. *questions* replaces the
    file built from the sentinel's own lists; a string is written as it is.
    """
    listed = _sentinel_questions(sentinel) if questions is None else questions
    files = {
        _PLAN_QUESTIONS_FILE: listed if isinstance(listed, str) else json.dumps(listed)
    }
    if plan_markdown is not None:
        files[_PLAN_DRAFT_FILE] = plan_markdown
    document = {
        "sentinel": sentinel,
        "settlements": [dict(item) for item in settlements],
        "posted_comment_ids": list(posted_comment_ids),
        "post_failure_reason": post_failure_reason,
    }
    return WritingReply(
        files,
        CodexRunResult(
            returncode=returncode,
            stdout="",
            stderr=stderr,
            output_file_content=json.dumps(document),
        ),
    )


def revise_turn_result(
    plan_markdown: str | None,
    *,
    returncode: int = 0,
    stderr: str = "",
    disputes: Sequence[Mapping[str, str]] | None = None,
    blocker: Mapping[str, str] | None = None,
    posted_comment_ids: Sequence[str] = (),
    post_failure_reason: str | None = None,
) -> WritingReply:
    """A PLAN revision or format re-emit turn: it edits the draft, then answers.

    ``None`` for *plan_markdown* leaves the draft alone. *disputes* belongs to the
    findings revision's schema and is left out when ``None``.
    """
    document: dict[str, object] = {
        "posted_comment_ids": list(posted_comment_ids),
        "post_failure_reason": post_failure_reason,
        "blocker": None if blocker is None else dict(blocker),
    }
    if disputes is not None:
        document["disputes"] = [dict(item) for item in disputes]
    return WritingReply(
        {} if plan_markdown is None else {_PLAN_DRAFT_FILE: plan_markdown},
        CodexRunResult(
            returncode=returncode,
            stdout="",
            stderr=stderr,
            output_file_content=json.dumps(document),
        ),
    )


# --- codex IMPL executor fakes (#3061) ------------------------------------------


def impl_sentinel(**overrides: object) -> str:
    """A framed ``stage2_impl`` ``AUTO_DEV_RESULT`` block for the codex IMPL turn.

    The defaults are a valid small ``stage_complete``; *overrides* replace
    top-level keys. The model-claimed git facts are deliberately wrong: cw
    stamps its own over them.
    """
    payload: dict[str, object] = {
        "schema_version": 4,
        "ticket_id": "T-1",
        "status": "stage_complete",
        "stage_reached": "stage2_impl",
        "scope": {
            "tier": "small",
            "files": 1,
            "lines_estimate": 20,
            "lines_actual": 7,
            "forbidden_touched": False,
        },
        "plan_source": "generated",
        "branch": "model/claimed-branch",
        "worktree_path": "/model/claimed/path",
        "fork_point_sha": "f" * 40,
        "commits": ["e" * 40],
        "pr": None,
        "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        "health": {
            "lowest_agent_confidence": "HIGH",
            "any_incomplete_risk": False,
            "shortcuts": [],
            "recommendation": "PROCEED",
            "downgrade_applied": False,
            "fix_loop_escalated": False,
        },
        "friction_highlights": [],
        "ambiguities": [],
        "blocker": None,
        "prior_pr_warnings": [],
        "next_actions": [],
    }
    payload.update(overrides)
    return f"<<<AUTO_DEV_RESULT\n{json.dumps(payload, indent=2)}\nAUTO_DEV_RESULT>>>"


def impl_turn_result(
    sentinel: str,
    returncode: int = 0,
    stderr: str = "",
    *,
    posted_comment_ids: Sequence[str] = ("1",),
    post_failure_reason: str | None = None,
) -> CodexRunResult:
    """An IMPL turn's result: the ``-o`` document, sentinel and post report."""
    document = {
        "sentinel": sentinel,
        "posted_comment_ids": list(posted_comment_ids),
        "post_failure_reason": post_failure_reason,
    }
    return CodexRunResult(
        returncode=returncode,
        stdout="",
        stderr=stderr,
        output_file_content=json.dumps(document),
    )


def editing_reply(
    worktree: Path, files: dict[str, str], result: CodexRunResult
) -> Callable[[list[str], str | None], CodexRunResult]:
    """A ``ScriptedCodexRunner`` reply that writes *files* under *worktree*.

    The worktree is bound here because a reply receives only ``(argv, stdin)``.
    Parent directories are created; the reply then returns *result*.
    """

    def _reply(_argv: list[str], _stdin: str | None) -> CodexRunResult:
        for relative, text in files.items():
            target = worktree / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return result

    return _reply


def station_findings_doc(
    role: str,
    *,
    severity: str | None = None,
    severities: Sequence[str] = (),
    status: str = "ok",
    detail: str = "checked the plan against the ticket",
    plan_fields: Mapping[str, object] | None = None,
    document_fields: Mapping[str, object] | None = None,
) -> CodexRunResult:
    """A plan review station's reply: a ``ReviewerFindingsDocument`` ``-o`` file.

    No *severity*: a clean document with a justified ``detail``. A *severity*
    adds one finding of it, and each of *severities* one more (a mixed-severity
    document, #3527); *status* ``degraded``/``failed`` keeps *detail* as the
    reason. *plan_fields* (#4246) are merged into every finding, for the Plan
    Reviewer's own schema (``check``, ``rule_id`` and the rest).
    """
    findings = [
        {
            "severity": each,
            "file": ".cw/plan.md",
            "line_start": None,
            "line_end": None,
            "summary": f"{each} finding from {role}",
            "consequence": "the plan would mislead the implementer",
            "suggested_fix": "revise the plan section",
            "evidence": "the plan text",
            "confidence": "HIGH",
            **(plan_fields or {}),
        }
        for each in ([] if severity is None else [severity]) + list(severities)
    ]
    document: dict[str, object] = {
        "reviewer_role": role,
        "status": status,
        "detail": detail,
        "findings": findings,
        **(document_fields or {}),
    }
    return CodexRunResult(
        returncode=0,
        stdout="",
        stderr="",
        output_file_content=json.dumps(document),
    )


def argv_has(*tokens: str) -> CodexMatcher:
    """A matcher true when every token occurs in the call's argv."""

    def _match(argv: list[str], _stdin: str | None) -> bool:
        return all(token in argv for token in tokens)

    return _match


# --- codex FINALIZE executor fakes (#3062) --------------------------------------


#: The comment id a scripted FINALIZE turn reports for its PR-link comment.
FINALIZE_COMMENT_ID = "IC_finalize_1"


def finalize_document(**overrides: object) -> str:
    """The FINALIZE turn's strict four-field ``-o`` report, as JSON text (#4604).

    The defaults are a completed turn that posted one comment; *overrides*
    replace fields (an extra key builds the strict-schema violation).
    """
    document: dict[str, object] = {
        "posted_comment_ids": [FINALIZE_COMMENT_ID],
        "post_failure_reason": None,
        "status": "stage_complete",
        "blocker": None,
    }
    document.update(overrides)
    return json.dumps(document)


def finalize_turn_result(
    document: str | None = None, returncode: int = 0, stderr: str = ""
) -> CodexRunResult:
    """A FINALIZE turn's result: *document* (default :func:`finalize_document`)."""
    return CodexRunResult(
        returncode=returncode,
        stdout="",
        stderr=stderr,
        output_file_content=finalize_document() if document is None else document,
    )


def finalize_describe_reply(
    document: str | None = None,
    *,
    title: str | None,
    body: str | None,
    override: str | None = None,
    returncode: int = 0,
    stderr: str = "",
) -> WritingReply:
    """A FINALIZE turn that writes its text files, then reports (#4604).

    ``None`` for *title*, *body* or *override* writes no such file.
    """
    files = {
        ".cw/finalize-pr-title.txt": title,
        ".cw/finalize-pr-body.md": body,
        ".cw/finalize-override.md": override,
    }
    return WritingReply(
        {name: text for name, text in files.items() if text is not None},
        finalize_turn_result(document, returncode, stderr),
    )


@dataclass(frozen=True)
class ScriptStub:
    """A stub script on disk plus the call log it appends to."""

    script: Path
    calls_path: Path

    def calls(self) -> list[list[str]]:
        """Each invocation's arguments (the script path excluded), in order."""
        if not self.calls_path.exists():
            return []
        return [
            line.split(GH_ARG_SEPARATOR)[:-1]
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
        ]


_PREP_PR_FINALIZE_STUB = """\
import sys

CALLS = {calls!r}
with open(CALLS, "a", encoding="utf-8") as handle:
    handle.write("\\x1f".join(sys.argv[1:]) + "\\x1f\\n")
if sys.argv[1] == "check-automerge-allowed":
    sys.stderr.write({check_stderr!r})
    sys.exit({check_exit})
if sys.argv[1] == "arm-automerge":
    with open(CALLS, encoding="utf-8") as handle:
        arms = sum(1 for line in handle if line.startswith("arm-automerge\\x1f"))
    if arms <= len({arm_refusals!r}):
        import json
        refusal = {arm_refusals!r}[arms - 1]
        sys.stdout.write(json.dumps({{"status": "failed", "gh_stderr": refusal}}))
        sys.exit(1)
    sys.stdout.write({arm_stdout!r})
    sys.stderr.write({arm_stderr!r})
    sys.exit({arm_exit})
if sys.argv[1] == "ci-hold" and sys.argv[2:3] in (["set"], ["status"], ["release"]):
    sys.stdout.write({hold_stdout!r}[sys.argv[2]])
    sys.stderr.write({hold_stderr!r})
    sys.exit({hold_exit})
if sys.argv[1] == "ready":
    sys.stdout.write({ready_stdout!r}.replace("<PR_NUMBER>", sys.argv[2]))
    sys.exit({ready_exit})
sys.exit(2)
"""

#: ``ready``'s default reply: the script's ``ReadyResult`` for an already-ready
#: PR (``status``, ``flipped``, ``gh_exit_code``, ``gh_stderr``, ``detail``).
_READY_STUB_STDOUT = (
    '{"pr_number": <PR_NUMBER>, "status": "already_ready", "flipped": false, '
    '"gh_exit_code": null, "gh_stderr": "", '
    '"detail": "isDraft read back false -- no gh pr ready call"}'
)

# What the stub's ``ci-hold`` answers on stdout when it exits 0, per action.
_HOLD_STUB_STDOUT = {
    "set": json.dumps({"hold": "set"}),
    "status": json.dumps({"state": "none", "evaluated": True, "gates": []}),
    "release": json.dumps({"hold": "released", "was": "none"}),
}


def stub_prep_pr_finalize(
    root: Path,
    *,
    check_exit: int = 0,
    check_stderr: str = "",
    arm_exit: int = 0,
    arm_stdout: str = "",
    arm_gh_stderr: str = "",
    arm_stderr: str = "",
    arm_refusals: tuple[str, ...] = (),
    hold_exit: int = 0,
    hold_stderr: str = "",
    ready_exit: int = 0,
    ready_stdout: str = _READY_STUB_STDOUT,
) -> ScriptStub:
    """A fake ``prep_pr_finalize.py`` at ``<root>/.claude/scripts/``.

    The file starts with ``#!<sys.executable>`` and is mode 0o755, so it runs
    by path (a markdown snippet's ``~/.claude/scripts/prep_pr_finalize.py``)
    as well as through ``[sys.executable, script]``.

    *root* is the worktree (repo-local copy) or ``Path.home()`` (the per-test
    HOME), the two places the arm resolves the script. ``check-automerge-allowed``
    exits *check_exit*; ``arm-automerge`` exits *arm_exit* and prints
    *arm_stdout* (default: a ``{"gh_stderr": ...}`` object when *arm_gh_stderr*
    is set). ``ci-hold set|status|release`` exit *hold_exit* and write
    *hold_stderr*; on exit 0 they print a ``none``-state JSON reply (the script
    text carries the literal ``ci-hold``, which the codex release probe looks
    for). ``ready <n>`` exits *ready_exit* and prints *ready_stdout* (default:
    the ``ReadyResult`` of an already-ready PR; ``<PR_NUMBER>`` is replaced by
    *n*). Any other subcommand exits 2. Every call is logged; read it with
    :meth:`ScriptStub.calls`. The n-th ``arm-automerge`` call, for n up to
    ``len(arm_refusals)``, prints ``{"status": "failed", "gh_stderr": <item>}``
    and exits 1; later calls follow *arm_exit*/*arm_stdout* (#3939).
    """
    scripts = root / ".claude" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    script = scripts / "prep_pr_finalize.py"
    calls = scripts / "prep_pr_finalize.calls"
    if not arm_stdout and arm_gh_stderr:
        arm_stdout = json.dumps({"status": "failed", "gh_stderr": arm_gh_stderr})
    script.write_text(
        f"#!{sys.executable}\n"
        + _PREP_PR_FINALIZE_STUB.format(
            calls=str(calls),
            check_stderr=check_stderr,
            check_exit=check_exit,
            arm_stdout=arm_stdout,
            arm_stderr=arm_stderr,
            arm_exit=arm_exit,
            arm_refusals=arm_refusals,
            hold_stdout=_HOLD_STUB_STDOUT
            if hold_exit == 0
            else dict.fromkeys(_HOLD_STUB_STDOUT, ""),
            hold_stderr=hold_stderr,
            hold_exit=hold_exit,
            ready_stdout=ready_stdout,
            ready_exit=ready_exit,
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return ScriptStub(script, calls)


#: One scripted ``FakeCwCli`` reply: a :class:`GhReply`, ``None`` (the CLI could
#: not finish), or a callable that sees the args and answers either.
CwReply = GhReply | None | Callable[[list[str]], GhReply | None]


class FakeCwCli:
    """In-process ``run_cw_cli`` double: scripted replies keyed by argv prefix.

    *replies* maps the space-joined leading args (``"review check-approval"``)
    to a :class:`GhReply`, ``None`` (the CLI could not finish), a callable
    taking the args and returning either, or a list of those, consumed in order
    with the last one repeating. The longest matching prefix wins; an unmatched
    call raises so a test never runs the real CLI.
    """

    def __init__(self, replies: Mapping[str, CwReply | list[CwReply]]):
        self._replies = {
            key: list(value) if isinstance(value, list) else [value]
            for key, value in replies.items()
        }
        self.calls: list[list[str]] = []
        self.cwds: list[Path] = []

    def __call__(
        self, worktree: Path, args: list[str], *, timeout: float = 0
    ) -> subprocess.CompletedProcess[str] | None:
        del timeout
        self.calls.append(list(args))
        self.cwds.append(worktree)
        line = " ".join(args)
        keys = [key for key in self._replies if line.startswith(key)]
        if not keys:
            msg = f"no scripted cw CLI reply for {line!r}"
            raise AssertionError(msg)
        queue = self._replies[max(keys, key=len)]
        scripted = queue.pop(0) if len(queue) > 1 else queue[0]
        reply = scripted(list(args)) if callable(scripted) else scripted
        if reply is None:
            return None
        return subprocess.CompletedProcess(
            [sys.executable, "-m", "cw", *args],
            reply.returncode,
            reply.stdout,
            reply.stderr,
        )


def _flag_text(args: list[str], flag: str) -> str:
    return Path(args[args.index(flag) + 1]).read_text(encoding="utf-8")


def signoff_render_echo(args: list[str]) -> GhReply:
    """``cw review signoff render`` for a client that has not opted in.

    Mirrors the real CLI: it reads ``--body-file`` and ``--current-body-file``
    and answers exit 3 with nothing printed when they match (ignoring CRLF and
    trailing newlines), else exit 0 with the ``--body-file`` text on stdout.
    """
    body = _flag_text(args, "--body-file")
    current = _flag_text(args, "--current-body-file")

    def _same(text: str) -> str:
        return text.replace("\r\n", "\n").rstrip("\n")

    if _same(body) == _same(current):
        return GhReply(3, "", "")
    return GhReply(0, body, "")


_CW_CLI_TARGETS = (
    "cw.stage_verification.finalize_gates.run_cw_cli",
    "cw.stage_verification.finalize_merge_gate.run_cw_cli",
    "cw.stage_verification.finalize_review_artifacts.run_cw_cli",
)


def stub_cw_cli(
    monkeypatch: pytest.MonkeyPatch,
    replies: Mapping[str, CwReply | list[CwReply]],
) -> FakeCwCli:
    """Replace ``run_cw_cli`` (every importing module) with a :class:`FakeCwCli`."""
    fake = FakeCwCli(replies)
    for target in _CW_CLI_TARGETS:
        monkeypatch.setattr(target, fake)
    return fake


def codex_usage_stdout(
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int,
    reasoning_output_tokens: int = 0,
    cache_write_input_tokens: int = 0,
    completed: bool = True,
) -> str:
    """A ``codex exec --json`` stdout shaped like the codex-cli 0.167.0 capture (#3063).

    The one place usage JSONL is built for tests. *completed* False swaps the
    terminal ``turn.completed`` for a ``turn.failed`` (no usage block).
    """
    lines: list[dict[str, Any]] = [
        {"type": "thread.started", "thread_id": "<THREAD_ID>"},
        {"type": "turn.started"},
    ]
    if completed:
        lines.append(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached_input_tokens,
                    "cache_write_input_tokens": cache_write_input_tokens,
                    "output_tokens": output_tokens,
                    "reasoning_output_tokens": reasoning_output_tokens,
                },
            }
        )
    else:
        lines.append({"type": "turn.failed", "error": {"message": "turn failed"}})
    return "".join(json.dumps(line) + "\n" for line in lines)


def stub_gh_api(tmp_path: Path, *, response: str, exit_code: int = 0) -> Path:
    """``gh`` stub for ``gh api`` that applies the caller's real ``--jq`` filter.

    *response* is the captured API body. The stub writes it to
    ``tmp_path/gh-api-response.json``, runs the ``--jq`` filter the step passes
    over it with ``/usr/bin/jq -r``, and exits with *exit_code* so a failed API
    call can be simulated. Any other subcommand is rejected with exit 2. The
    argv is recorded to ``gh.calls`` like every other stub here.
    """
    (tmp_path / "gh-api-response.json").write_text(response, encoding="utf-8")
    return write_bin_stub(
        tmp_path,
        "gh",
        "#!/bin/sh\n"
        f"{_recording_prelude()}"
        'if [ "$1" != "api" ]; then\n'
        '  echo "unexpected gh invocation: $@" >&2\n'
        "  exit 2\n"
        "fi\n"
        f"{_capture_option('--jq', 'jq_filter')}"
        f"if [ {exit_code} -ne 0 ]; then\n"
        f"  exit {exit_code}\n"
        "fi\n"
        'if [ -n "$jq_filter" ]; then\n'
        '  /usr/bin/jq -r "$jq_filter" < "$(dirname "$0")/../gh-api-response.json"\n'
        "else\n"
        '  cat "$(dirname "$0")/../gh-api-response.json"\n'
        "fi\n",
    )


def stub_gh_api_routes(tmp_path: Path, routes: Mapping[str, tuple[int, str]]) -> Path:
    """:func:`stub_gh_api` for a script that calls several endpoints (#4496).

    *routes* maps a URL fragment to ``(exit_code, response)``; the first
    fragment found in the argv answers. A zero exit prints the response through
    the caller's ``--jq`` filter (``/usr/bin/jq -r``), a non-zero exit prints
    nothing. A call matching no fragment, or any subcommand but ``api``, exits
    2. The argv is recorded to ``gh.calls``.
    """
    arms: list[str] = []
    for index, (fragment, (exit_code, response)) in enumerate(routes.items()):
        name = f"gh-route-{index}.json"
        (tmp_path / name).write_text(response, encoding="utf-8")
        arms.append(
            f"  *{shlex.quote(fragment)}*) code={exit_code} body={name} ;;\n",
        )
    return write_bin_stub(
        tmp_path,
        "gh",
        "#!/bin/sh\n"
        f"{_recording_prelude()}"
        'if [ "$1" != "api" ]; then\n'
        '  echo "unexpected gh invocation: $*" >&2\n'
        "  exit 2\n"
        "fi\n"
        f"{_capture_option('--jq', 'jq_filter')}"
        'case "$*" in\n'
        f"{''.join(arms)}"
        '  *) echo "unrouted gh api call: $*" >&2; exit 2 ;;\n'
        "esac\n"
        'if [ "$code" -ne 0 ]; then\n'
        '  exit "$code"\n'
        "fi\n"
        'if [ -n "$jq_filter" ]; then\n'
        '  /usr/bin/jq -r "$jq_filter" < "$DIR/../$body"\n'
        "else\n"
        '  cat "$DIR/../$body"\n'
        "fi\n",
    )
