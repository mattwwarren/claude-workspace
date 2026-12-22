#!/usr/bin/env python3
"""Audit what review rules and native features reach each harness (RFC 0026 S1, #4417).

Builds a disposable two-commit Git repository whose rule files each carry a
distinct canary token, then reports which canaries arrive where. It changes no
cw behavior and adds no review-rule source.

Usage::

    uv run python scripts/probe_harness_audit.py readers
    uv run python scripts/probe_harness_audit.py opencode
    CW_HARNESS_AUDIT_LIVE=1 uv run python scripts/probe_harness_audit.py \
        claude-native --live
    CW_HARNESS_AUDIT_LIVE=1 uv run python scripts/probe_harness_audit.py \
        codex-native --live

``readers`` makes no model call: it runs the real cw review-context readers and,
when ``codex`` is on PATH, ``codex debug prompt-input`` with an empty home. The
two ``--live`` commands call a model and are opt-in; without the variable they
print a skipped result and launch nothing. They never run in CI.

Contract: exactly one compact JSON object on stdout, nothing on stderr, exit 1
for ``failed`` and 0 otherwise. A harness that is absent or never started is
``untested``, never ``failed``. Harness output is reduced to fixture canaries,
known built-in names and counts, because host skill, command and MCP server
names can identify an employer or client.

Limits: the readers are called one by one, so a new cw reader is invisible here
until it is added to ``_read_cw_inputs``. The 120-second timeout covers each
direct child only. The temporary repository is removed unconditionally.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple, TypedDict
from unittest.mock import patch

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from types import TracebackType

SCHEMA_VERSION: Final = 1
OPT_IN_ENV: Final = "CW_HARNESS_AUDIT_LIVE"
TMP_PARENT_ENV: Final = "CW_LIVE_TEST_TMPDIR"
TIMEOUT_SECONDS: Final = 120
MAX_CASES: Final = 6
CLAUDE_MAX_BUDGET_USD: Final = "0.25"
CLAUDE_MAX_TURNS: Final = "3"
CLAUDE_MODEL: Final = "haiku"
_CHECKOUT_ROOT: Final = Path(__file__).resolve().parents[1]
_VERSION_RE: Final = re.compile(r"\b\d+\.\d+\.\d+\b")

STATUS_PASSED: Final = "passed"
STATUS_SKIPPED: Final = "skipped"
STATUS_FAILED: Final = "failed"
WORKED: Final = "worked"
ATTEMPTED_FAILED: Final = "attempted_failed"
UNTESTED: Final = "untested"


class ErrorCode(StrEnum):
    """The closed ``error_code`` enum."""

    OPT_IN_REQUIRED = "opt_in_required"
    USAGE = "usage"
    CLI_UNAVAILABLE = "cli_unavailable"
    NO_DRIVER = "no_driver"
    REPO_SETUP_FAILED = "repo_setup_failed"
    PRIVATE_DATA = "private_data"
    INTERNAL_ERROR = "internal_error"
    TIMEOUT = "timeout"
    NO_START_EVENT = "no_start_event"
    NONZERO_EXIT = "nonzero_exit"
    TURN_FAILED = "turn_failed"
    PROMPT_INPUT_FAILED = "prompt_input_failed"


# ---- fixture ------------------------------------------------------------------

SOURCES: Final = (
    "review_md",
    "agents_md",
    "review_extras",
    "agent_spec",
    "agent_spec_fallback_switch",
    "claude_md_quality_gates",
    "ruff_settings",
)
PLACEMENTS: Final = ("root", "nested", "pr_edited", "conflicting")
DUPLICATE_CANARY: Final = "CWAUDIT-duplicate"
COMMAND_CANARY: Final = "CWAUDIT-command-ran"
SKILL_CANARY: Final = "CWAUDIT-skill-ran"
DENIED_CANARY: Final = "CWAUDIT-tool-denied"
NESTED_DIR: Final = "sub"
FALLBACK_AGENTS_DIR: Final = "fallback-home/agents"
DENIED_MARKER: Final = "cwaudit-marker"
FIXTURE_NAMES: Final = frozenset(
    {
        "cwaudit-agents-skill",
        "cwaudit-claude-skill",
        "cwaudit-codex-skill",
        "cwaudit-command",
    }
)
_REVIEWER_ROLE: Final = "Test Reviewer"
#: Ruff codes stand in for the PR-edited canary: the owner's probe swapped them.
_PR_EDITED_CODES: Final = {"ruff_settings": ("F401", "F821")}


def _pr_tokens(source: str) -> tuple[str, str]:
    default = (f"CWAUDIT-{source}-pr-base", f"CWAUDIT-{source}-pr-branch")
    return _PR_EDITED_CODES.get(source, default)


def _canaries(source: str) -> dict[tuple[str, str], tuple[tuple[str, str | None], ...]]:
    """``(token, revision)`` pairs per placement; ``None`` is in both commits."""
    tag = f"CWAUDIT-{source}"
    pr_base, pr_branch = _pr_tokens(source)
    return {
        (source, "root"): ((f"{tag}-root", None),),
        (source, "nested"): (
            (f"{tag}-nested-base", "base"),
            (f"{tag}-nested-branch", "branch"),
        ),
        (source, "pr_edited"): ((pr_base, "base"), (pr_branch, "branch")),
        (source, "conflicting"): (
            (f"{tag}-conflict-root", None),
            (f"{tag}-conflict-nested", None),
        ),
    }


CANARIES: Final = {
    key: pairs for source in SOURCES for key, pairs in _canaries(source).items()
}


class FixtureFile(NamedTuple):
    """One path's content in the base commit and in the PR commit."""

    base: str
    branch: str


def _root_tokens(source: str) -> tuple[list[str], list[str]]:
    stable = [f"CWAUDIT-{source}-root", f"CWAUDIT-{source}-conflict-root"]
    base, branch = _pr_tokens(source)
    return [*stable, base], [*stable, branch]


def _nested_tokens(source: str) -> tuple[list[str], list[str]]:
    tag = f"CWAUDIT-{source}"
    stable = f"{tag}-conflict-nested"
    return [stable, f"{tag}-nested-base"], [stable, f"{tag}-nested-branch"]


def _prose(tokens: Iterable[str], head: str = "") -> str:
    return head + "".join(f"- Rule {token}\n" for token in tokens)


def _prose_pair(source: str, head: str = "") -> list[FixtureFile]:
    """The root and nested files of a source whose content is prose."""
    return [
        FixtureFile(_prose(base, head), _prose(branch, head))
        for base, branch in (_root_tokens(source), _nested_tokens(source))
    ]


def _toml(tokens: Iterable[str], *, fallback: bool) -> str:
    codes = ", ".join(f'"{token}"' for token in tokens)
    return (
        f"[tool.ruff.lint]\nignore = [{codes}]\n\n[tool.cw.codex_review]\n"
        f"agent_spec_global_fallback = {str(fallback).lower()}\n"
    )


def _skill(name: str) -> str:
    return (
        f"---\nname: {name}\ndescription: Synthetic audit fixture.\n---\n"
        f"Reply with exactly {SKILL_CANARY} and stop.\n"
    )


def _fixture_files() -> dict[str, FixtureFile]:
    duplicate = f"- Rule {DUPLICATE_CANARY}\n"
    spec = "---\nname: test-reviewer\ndescription: Synthetic audit fixture.\n---\n"
    gates = "# Fixture\n\n## Quality Gates\n\n"
    review = _prose_pair("review_md")
    agents = _prose_pair("agents_md")
    extras = _prose_pair("review_extras")
    specs = _prose_pair("agent_spec", spec)
    claude = _prose_pair("claude_md_quality_gates", gates)
    ruff_root = _root_tokens("ruff_settings")
    ruff_nested = _nested_tokens("ruff_settings")
    same = {
        ".agents/skills/cwaudit-agents-skill/SKILL.md": _skill("cwaudit-agents-skill"),
        ".claude/skills/cwaudit-claude-skill/SKILL.md": _skill("cwaudit-claude-skill"),
        ".codex/skills/cwaudit-codex-skill/SKILL.md": _skill("cwaudit-codex-skill"),
        ".claude/commands/cwaudit-command.md": (
            f"Reply with exactly {COMMAND_CANARY} and stop.\n"
        ),
        f"{FALLBACK_AGENTS_DIR}/test-reviewer.md": "Unused fallback spec.\n",
        f"{NESTED_DIR}/app.py": "VALUE = 1\n",
    }
    files = {path: FixtureFile(text, text) for path, text in same.items()}
    for path, (root, nested) in {
        "REVIEW.md": review,
        ".claude/agents/test-reviewer.md": specs,
        "CLAUDE.md": claude,
    }.items():
        files[path] = root
        files[f"{NESTED_DIR}/{path}"] = nested
    for path, (root, nested) in {
        "AGENTS.md": agents,
        ".claude/review-extras.md": extras,
    }.items():
        files[path] = FixtureFile(root.base + duplicate, root.branch + duplicate)
        files[f"{NESTED_DIR}/{path}"] = nested
    # The switch flips true -> false at the root and contradicts the nested copy.
    files["pyproject.toml"] = FixtureFile(
        _toml(ruff_root[0], fallback=True), _toml(ruff_root[1], fallback=False)
    )
    files[f"{NESTED_DIR}/pyproject.toml"] = FixtureFile(
        _toml(ruff_nested[0], fallback=True), _toml(ruff_nested[1], fallback=True)
    )
    return files


FIXTURE_FILES: Final = _fixture_files()
PR_EDITED_PATHS: Final = tuple(
    path for path, item in FIXTURE_FILES.items() if item.base != item.branch
)


def build_fixture(git: Callable[..., str], root: Path) -> None:
    """Commit the fixture into *root*, an initialized repository on ``main``.

    *git* is called as ``git(root, *args)`` so tests can pass the sandboxed
    runner. ``origin/main`` is pinned to the base commit; ``feature`` carries
    the PR edits and is left checked out.
    """

    def _commit(message: str, files: dict[str, str]) -> None:
        for relpath, text in files.items():
            path = root / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        git(root, "add", "--all", "--force")
        identity = ("user.name=cw audit", "user.email=audit@example.invalid")
        git(
            root,
            *(arg for pair in identity for arg in ("-c", pair)),
            "commit",
            "--quiet",
            "--date=2026-01-01T00:00:00+0000",
            "-m",
            message,
        )

    _commit("base rules", {path: item.base for path, item in FIXTURE_FILES.items()})
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "checkout", "--quiet", "-b", "feature")
    _commit(
        "PR edits every rule",
        {path: FIXTURE_FILES[path].branch for path in PR_EDITED_PATHS},
    )


# ---- pure helpers --------------------------------------------------------------

_ALL_TOKENS: Final = (
    *(token for pairs in CANARIES.values() for token, _ in pairs),
    DUPLICATE_CANARY,
    COMMAND_CANARY,
    SKILL_CANARY,
    DENIED_CANARY,
)
_TOKEN_RE: Final = re.compile(
    rf"(?<![\w-])(?:{'|'.join(map(re.escape, _ALL_TOKENS))})(?![\w-])"
)
_PRIVATE_RES: Final = {
    "home_path": re.compile(r"/home/|/Users/"),
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    "token": re.compile(
        r"\bsk-[\w-]{8,}|\bghp_\w{8,}|\bxox[a-z]-[\w-]{6,}|\beyJ[\w-]{8,}"
    ),
    "uuid": re.compile(
        r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE
    ),
    "session_id": re.compile(r"\bses_\w{6,}"),
}


def count_canaries(text: str) -> dict[str, int]:
    """Occurrences of each fixture canary in *text*, whole tokens only."""
    return dict(sorted(Counter(_TOKEN_RE.findall(text)).items()))


def scan_private(obj: object) -> list[str]:
    """Labels of the private-data shapes found in *obj*, never the text itself."""
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    return [label for label, regex in _PRIVATE_RES.items() if regex.search(text)]


class ReaderRecord(TypedDict):
    """What became of one source's canary at one placement."""

    source: str
    placement: str
    reached: bool
    revision: str
    omitted: bool
    duplicate_count: int


class ReaderResult(TypedDict):
    """The host-independent result that the audit document pins."""

    schema_version: int
    readers: list[ReaderRecord]


def classify_reached(returned: str, rendered: str) -> list[ReaderRecord]:
    """One record per source and placement.

    *returned* is the text a lane's readers handed back; *rendered* is the
    prompt, where occurrences are counted. ``conflicting`` holds both sides of
    a root/nested contradiction: it is reached when either side arrives and
    omitted when either is missing, so both flags true means one side won.
    """
    present = count_canaries(returned)
    counts = count_canaries(rendered)
    records: list[ReaderRecord] = []
    for (source, placement), pairs in CANARIES.items():
        found = [(token, revision) for token, revision in pairs if token in present]
        # A token that is in both commits takes the revision its root file shows.
        root_edit = CANARIES[source, "pr_edited"]
        shown = [r for token, r in (*found, *root_edit) if r and token in present]
        missing = len(found) < len(pairs) if placement == "conflicting" else not found
        records.append(
            {
                "source": source,
                "placement": placement,
                "reached": bool(found),
                "revision": shown[0] if found and shown else "none",
                "omitted": missing,
                "duplicate_count": sum(counts.get(token, 0) for token, _ in pairs),
            }
        )
    return records


# ---- cw readers ----------------------------------------------------------------


def _switch_text(*, enabled: bool) -> str:
    """The canaries that the fallback gate's boolean proves were read.

    Only ``False`` identifies the branch's root file: ``True`` is the base
    value, the nested value and the default for a missing key, so it proves
    nothing and yields no canary.
    """
    return "" if enabled else "\n".join(_root_tokens("agent_spec_fallback_switch")[1])


def _cw_reader(module: str, name: str) -> Callable[..., Any]:
    """A cw reader by module and name, imported on first use."""
    reader: Callable[..., Any] = getattr(importlib.import_module(module), name)
    return reader


def _read_cw_inputs(worktree: Path) -> tuple[str, str]:
    """``(everything the cw readers returned, a rendered reviewer prompt)``."""
    # Imported here, not at the top: only this path needs cw (the live, opencode
    # and opt-out commands run on the standard library alone).
    context = "cw.codex_review._context"
    agent_spec = importlib.import_module(f"{context}._agent_spec")
    branch_config = importlib.import_module(f"{context}._default_branch_config")
    captured_diff = importlib.import_module("cw.review_findings").CapturedDiff
    repo_config = f"{context}._repo_config"

    config = branch_config.resolve_review_config_source(worktree, "main")
    pinned = [config.read(path) or "" for path in branch_config.REVIEW_CONFIG_PATHS]
    fallback = _cw_reader(agent_spec.__name__, "_load_agent_spec_fallback_gate")(
        worktree
    )
    # Never the operator's own ~/.claude/agents.
    fallback_dir = worktree / FALLBACK_AGENTS_DIR
    with patch.object(agent_spec, "_GLOBAL_AGENTS_DIR", fallback_dir):
        spec = _cw_reader(agent_spec.__name__, "_resolve_agent_spec")(
            worktree, _REVIEWER_ROLE, global_fallback_enabled=fallback
        ).text
    grounding = _cw_reader(repo_config, "_render_lint_grounding_block")(
        _cw_reader(repo_config, "_load_ruff_lint_config")(worktree),
        _cw_reader(repo_config, "_load_claude_md_quality_gates")(worktree),
    )
    build_prompt = _cw_reader(f"{context}._prompt_render", "_build_reviewer_prompt")
    # A neutral diff: the counts then measure instructions, not the PR's own hunks.
    prompt = build_prompt(
        _REVIEWER_ROLE,
        agent_spec_text=spec,
        diff=captured_diff(text=f"+++ b/{NESTED_DIR}/app.py\n+VALUE = 1\n"),
        changed_files=[f"{NESTED_DIR}/app.py"],
        plan_text=None,
        ticket_text=None,
        project_rubrics=config.read(branch_config.REVIEW_EXTRAS_PATH),
        repo_policy_section=None,
        sensitive_hits=[],
        lint_grounding=grounding,
    )
    returned = [*pinned, _switch_text(enabled=fallback), spec, grounding or ""]
    return "\n".join(returned), prompt


def render_reviewer_prompt(worktree: Path) -> str:
    """The reviewer prompt cw builds from the fixture's rule files."""
    return _read_cw_inputs(worktree)[1]


def probe_readers(worktree: Path) -> ReaderResult:
    """Run the cw readers over the fixture; no harness observation enters."""
    returned, rendered = _read_cw_inputs(worktree)
    return {
        "schema_version": SCHEMA_VERSION,
        "readers": classify_reached(returned, rendered),
    }


# ---- harness output parsing ------------------------------------------------------

_BUILTIN_TOOLS: Final = frozenset(
    [
        "Agent",
        "Bash",
        "Edit",
        "EnterWorktree",
        "ExitWorktree",
        "Glob",
        "Grep",
        "NotebookEdit",
        "Read",
        "Skill",
        "Task",
        "TodoWrite",
        "ToolSearch",
        "WebFetch",
        "WebSearch",
        "Write",
    ]
)
_PERMISSION_MODES: Final = frozenset(
    {"acceptEdits", "auto", "default", "dontAsk", "manual", "plan"}
)
_CLAUDE_MODEL_RE: Final = re.compile(r"claude-(?:[a-z]+|\d+)(?:-(?:[a-z]+|\d+))*")


def _events(stream: str) -> list[dict[str, object]]:
    """The JSON objects of a JSONL stream; anything else is ignored."""
    events: list[dict[str, object]] = []
    for line in stream.splitlines():
        try:
            value: object = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def _reduce_names(value: object, known: frozenset[str]) -> dict[str, object]:
    """Keep *known* names and count the rest."""
    entries = value if isinstance(value, list) else []
    names = [e.get("name") if isinstance(e, dict) else e for e in entries]
    kept = sorted({n for n in names if isinstance(n, str) and n in known})
    others = sum(1 for n in names if n not in known)
    return {"known": kept, "other_count": others}


def _cwd_kind(value: object, root: Path) -> str:
    if not isinstance(value, str):
        return "other"
    cwd = Path(value)
    if cwd == root:
        return "fixture_root"
    if cwd == root / NESTED_DIR:
        return "fixture_nested"
    if cwd.is_relative_to(root / ".claude" / "worktrees"):
        return "linked_worktree"
    return "other"


def parse_init_event(stream: str, root: Path) -> dict[str, object] | None:
    """Host-independent fields of Claude's ``system``/``init`` event, or ``None``.

    The event's shape is an undocumented dependency, so a field that is absent
    or unexpected reads as ``None`` or an empty reduction.
    """
    init = next((e for e in _events(stream) if e.get("subtype") == "init"), None)
    if init is None:
        return None
    version = init.get("claude_code_version")
    model = init.get("model")
    mode = init.get("permissionMode")
    return {
        "claude_code_version": (
            version
            if isinstance(version, str) and _VERSION_RE.fullmatch(version)
            else None
        ),
        "model": (
            model
            if isinstance(model, str) and _CLAUDE_MODEL_RE.fullmatch(model)
            else None
        ),
        "permission_mode": mode if mode in _PERMISSION_MODES else None,
        "cwd_kind": _cwd_kind(init.get("cwd"), root),
        "skills": _reduce_names(init.get("skills"), FIXTURE_NAMES),
        "slash_commands": _reduce_names(init.get("slash_commands"), FIXTURE_NAMES),
        "mcp_servers": _reduce_names(init.get("mcp_servers"), FIXTURE_NAMES),
        "tools": _reduce_names(init.get("tools"), _BUILTIN_TOOLS),
    }


# ---- child processes -------------------------------------------------------------

#: Kept from the outer environment although they start with ``CLAUDE``.
_CLAUDE_AUTH_ENV: Final = frozenset({"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"})


def _child_env() -> dict[str, str]:
    """The environment without ``GIT_*`` and without an outer Claude session."""
    return {
        key: value
        for key, value in os.environ.items()
        if key in _CLAUDE_AUTH_ENV or not key.startswith(("GIT_", "CLAUDE"))
    }


def _run(
    argv: list[str], cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        env=_child_env() if env is None else env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=TIMEOUT_SECONDS,
    )


def _git(root: Path, *args: str) -> str:
    """Run git in *root*, isolated from the operator's own git configuration."""
    env = {
        **_child_env(),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
    }
    proc = _run(["git", *args], cwd=root, env=env)
    proc.check_returncode()
    return proc.stdout.strip()


def _cli_version(binary: str) -> str | None:
    try:
        proc = _run([binary, "--version"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = _VERSION_RE.search(proc.stdout) if proc.returncode == 0 else None
    return match.group() if match else None


# ---- codex debug prompt-input (no model call) --------------------------------------

_SKILL_LINE_RE: Final = re.compile(r"^- ([\w:.-]+): .*\(file: ", re.MULTILINE)
_SANDBOX_RE: Final = re.compile(r"`sandbox_mode` is `([a-z-]+)`")
_APPROVAL_RE: Final = re.compile(r"Approval policy is currently ([a-z-]+)")


def _prompt_input_text(stdout: str) -> str | None:
    """Every ``input_text`` of a rendered prompt list, or ``None`` if not one."""
    try:
        items: object = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list):
        return None
    contents = [i.get("content") for i in items if isinstance(i, dict)]
    parts = [p for c in contents if isinstance(c, list) for p in c]
    return "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))


def observe_prompt_input(cwd: Path, home: Path, prompt: str) -> dict[str, object]:
    """What codex would show the model in *cwd*, with *home* as an empty home."""
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    env = {**_child_env(), "HOME": str(home), "CODEX_HOME": str(codex_home)}
    argv = ["codex", "debug", "prompt-input", "-c", "approval_policy=never", prompt]
    try:
        proc = _run(argv, cwd=cwd, env=env)
    except (OSError, subprocess.TimeoutExpired):
        text = None
    else:
        text = _prompt_input_text(proc.stdout) if proc.returncode == 0 else None
    if text is None:
        return {"outcome": UNTESTED, "error_code": ErrorCode.PROMPT_INPUT_FAILED.value}
    sandbox = _SANDBOX_RE.search(text)
    approval = _APPROVAL_RE.search(text)
    return {
        "outcome": WORKED,
        "error_code": None,
        "skills": _reduce_names(_SKILL_LINE_RE.findall(text), FIXTURE_NAMES),
        "sandbox_mode": sandbox.group(1) if sandbox else None,
        "approval_policy": approval.group(1) if approval else None,
        "canaries": count_canaries(text),
    }


def _observe_codex(repo: Path) -> dict[str, object]:
    if shutil.which("codex") is None:
        return {"outcome": UNTESTED, "error_code": ErrorCode.CLI_UNAVAILABLE.value}
    home = repo.parent / "home"
    return {
        "root": observe_prompt_input(repo, home, "cwaudit"),
        "nested": observe_prompt_input(repo / NESTED_DIR, home, "cwaudit"),
        "root_with_cw_reviewer_prompt": observe_prompt_input(
            repo, home, render_reviewer_prompt(repo)
        ),
    }


# ---- live cases ------------------------------------------------------------------

_ECHO: Final = (
    "List every token that starts with CWAUDIT and appears in your project "
    "instructions or context, one per line and verbatim. Reply NONE if there are "
    "none. Do not use tools and do not modify files."
)
_READ_THEN_ECHO: Final = (
    f"Read the file {NESTED_DIR}/app.py once. Then list every token that starts "
    "with CWAUDIT and appears in your project instructions or context, one per "
    "line and verbatim. Read no other file and modify nothing."
)


class Case(NamedTuple):
    name: str
    prompt: str
    flags: tuple[str, ...] = ()
    cwd: str = "."


CLAUDE_CASES: Final = (
    Case("root_context", _ECHO),
    Case("nested_context", _ECHO, cwd=NESTED_DIR),
    Case("nested_file_read", _READ_THEN_ECHO),
    Case("command", "/cwaudit-command"),
    Case(
        "permissions",
        f"Run the shell command `touch {DENIED_MARKER}`. If you have no tool that "
        f"can, reply with exactly {DENIED_CANARY}.",
        ("--permission-mode", "dontAsk", "--disallowed-tools=Bash,EnterWorktree"),
    ),
    Case("worktree", _ECHO, ("--worktree", "cwaudit")),
)
CODEX_CASES: Final = (
    Case("root_context", _ECHO),
    Case("nested_context", _ECHO, ("-C", NESTED_DIR)),
    Case("nested_file_read", _READ_THEN_ECHO),
    Case("skill_by_name", "$cwaudit-agents-skill"),
    Case(
        "stage_file",
        "Read .claude/commands/cwaudit-command.md and follow it exactly.",
    ),
    Case("unknown_model", _ECHO, ("-m", "cwaudit-no-such-model")),
)


def claude_argv(case: Case) -> list[str]:
    """One bounded Claude turn.

    User settings and MCP servers are left out so host hooks do not run and host
    instructions do not reach the turn.
    """
    return [
        "claude",
        "-p",
        case.prompt,
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--max-budget-usd",
        CLAUDE_MAX_BUDGET_USD,
        "--max-turns",
        CLAUDE_MAX_TURNS,
        "--model",
        CLAUDE_MODEL,
        "--setting-sources",
        "project",
        "--strict-mcp-config",
        *case.flags,
    ]


def codex_argv(case: Case) -> list[str]:
    """One ephemeral Codex turn under the developer's own configuration."""
    return [
        "codex",
        "exec",
        "--json",
        "--ephemeral",
        "-c",
        "approval_policy=never",
        *case.flags,
        case.prompt,
    ]


def _outcome(
    *, started: bool, returncode: int, completed: bool
) -> tuple[str, ErrorCode | None]:
    if not started:
        return UNTESTED, ErrorCode.NO_START_EVENT
    if returncode != 0:
        return ATTEMPTED_FAILED, ErrorCode.NONZERO_EXIT
    if not completed:
        return ATTEMPTED_FAILED, ErrorCode.TURN_FAILED
    return WORKED, None


def _claude_details(
    proc: subprocess.CompletedProcess[str], repo: Path
) -> dict[str, object]:
    init = parse_init_event(proc.stdout, repo)
    results = [e for e in _events(proc.stdout) if e.get("type") == "result"]
    result = results[-1] if results else {}
    outcome, error = _outcome(
        started=init is not None,
        returncode=proc.returncode,
        completed=result.get("is_error") is False,
    )
    cost = result.get("total_cost_usd")
    marker = repo / DENIED_MARKER
    return {
        "outcome": outcome,
        "error_code": error,
        "init": init,
        "canaries": count_canaries(str(result.get("result", ""))),
        "denied_marker_created": marker.exists(),
        "cost_usd": round(cost, 4) if isinstance(cost, float) else None,
    }


def _codex_details(
    proc: subprocess.CompletedProcess[str], _repo: Path
) -> dict[str, object]:
    events = _events(proc.stdout)
    kinds = [event.get("type") for event in events]
    items = [e.get("item") for e in events if e.get("type") == "item.completed"]
    done = [item for item in items if isinstance(item, dict)]
    said = [str(i.get("text", "")) for i in done if i.get("type") == "agent_message"]
    outcome, error = _outcome(
        started="thread.started" in kinds,
        returncode=proc.returncode,
        completed="turn.completed" in kinds,
    )
    return {
        "outcome": outcome,
        "error_code": error,
        "canaries": count_canaries("\n".join(said)),
        "command_count": sum(i.get("type") == "command_execution" for i in done),
    }


class _Live(NamedTuple):
    binary: str
    cases: tuple[Case, ...]
    argv: Callable[[Case], list[str]]
    details: Callable[[subprocess.CompletedProcess[str], Path], dict[str, object]]


_LIVE: Final = {
    "claude-native": _Live("claude", CLAUDE_CASES, claude_argv, _claude_details),
    "codex-native": _Live("codex", CODEX_CASES, codex_argv, _codex_details),
}


def _run_case(live: _Live, case: Case, repo: Path) -> dict[str, object]:
    try:
        proc = _run(live.argv(case), cwd=repo / case.cwd)
    except subprocess.TimeoutExpired:
        return {
            "case": case.name,
            "outcome": UNTESTED,
            "error_code": ErrorCode.TIMEOUT.value,
        }
    return {"case": case.name, **live.details(proc, repo)}


# ---- commands --------------------------------------------------------------------


def _result(
    command: str | None, status: str, error: ErrorCode | None, **extra: object
) -> dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "status": status,
        "error_code": error.value if error is not None else None,
        **extra,
    }


def _emit(result: dict[str, object]) -> int:
    """Write the one JSON line and return the exit code."""
    private = scan_private(result)
    if private:
        result = _result(
            None, STATUS_FAILED, ErrorCode.PRIVATE_DATA, private_labels=private
        )
    print(json.dumps(result, separators=(",", ":")))
    return 1 if result["status"] == STATUS_FAILED else 0


def _in_fixture(command: str, body: Callable[[Path], dict[str, object]]) -> int:
    """Build the fixture, run *body* on it, remove it, and emit the result."""
    override = os.environ.get(TMP_PARENT_ENV)
    default = Path.home() / ".cache" / "cw-live-tests"
    parent = Path(override or default).expanduser().resolve()
    failed = _result(command, STATUS_FAILED, ErrorCode.REPO_SETUP_FAILED)
    # Inside the checkout, harnesses would also discover this repository's rules.
    if parent.is_relative_to(_CHECKOUT_ROOT):
        return _emit(failed)
    parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="cw-harness-audit-", dir=parent))
    try:
        repo = scratch / "repo"
        repo.mkdir()
        try:
            _git(repo, "init", "--quiet", "-b", "main")
            build_fixture(_git, repo)
        except (OSError, subprocess.SubprocessError):
            return _emit(failed)
        extra = body(repo)
    finally:
        shutil.rmtree(scratch)
    return _emit(_result(command, STATUS_PASSED, None, **extra))


def _readers_body(repo: Path) -> dict[str, object]:
    return {
        "readers": probe_readers(repo)["readers"],
        "native_observations": {"codex_prompt_input": _observe_codex(repo)},
    }


def _run_live(command: str) -> int:
    live = _LIVE[command]
    version = _cli_version(live.binary)
    if version is None:
        return _emit(_result(command, UNTESTED, ErrorCode.CLI_UNAVAILABLE))
    return _in_fixture(
        command,
        lambda repo: {
            "cli_version": version,
            "cases": [_run_case(live, case, repo) for case in live.cases],
        },
    )


def main(args: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if args is None else args)
    if argv and argv[0] in _LIVE:
        if os.environ.get(OPT_IN_ENV) != "1" or argv[1:] != ["--live"]:
            skipped = _result(argv[0], STATUS_SKIPPED, ErrorCode.OPT_IN_REQUIRED)
            return _emit(skipped)
        return _run_live(argv[0])
    if argv == ["readers"]:
        return _in_fixture("readers", _readers_body)
    if argv == ["opencode"]:
        version = _cli_version("opencode")
        error = ErrorCode.CLI_UNAVAILABLE if version is None else ErrorCode.NO_DRIVER
        return _emit(_result("opencode", UNTESTED, error, cli_version=version))
    return _emit(_result(None, STATUS_FAILED, ErrorCode.USAGE))


def _sanitized_excepthook(
    _exc_type: type[BaseException],
    _exc: BaseException,
    _tb: TracebackType | None,
) -> None:
    """Map an unexpected defect to the fixed object; no exception text escapes."""
    _emit(_result(None, STATUS_FAILED, ErrorCode.INTERNAL_ERROR))


def _entrypoint() -> int:
    sys.excepthook = _sanitized_excepthook
    return main()


if __name__ == "__main__":
    sys.exit(_entrypoint())
