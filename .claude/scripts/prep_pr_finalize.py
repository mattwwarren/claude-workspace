#!/usr/bin/env python3
"""
Post-ship validation: verify a PR was actually created and emit a structured
ship summary.

Used by /prep-pr (Step 8/10) and /auto-dev (Step 4c) to enforce that the project
ship-it command actually produced a PR. Without this, Claude can claim "shipped"
while having skipped /ship-it entirely.

Subcommands:
  verify     Run all checks, exit non-zero if any required check fails.
             Emits a markdown ship summary to stdout, or JSON with --json.

Checks (all required unless flagged optional):
  - Current branch is not main/master
  - Branch is pushed to origin and origin SHA matches local HEAD
  - PR exists for this branch (gh pr view succeeds)
  - PR head SHA matches local HEAD
  - Auto-merge is enabled, or the PR is already MERGED (optional,
    --require-automerge; downgraded to optional regardless when
    .claude/project-config.yaml sets pr.auto_merge: false — see
    check-automerge-allowed below)
  - Monitor is registered (optional, --require-monitor; downgraded to
    optional regardless when .claude/project-config.yaml sets
    pr.auto_merge: false, since such a repo never registers a monitor, #3548;
    both also downgraded, with a distinct warning, while a CI-evidence hold
    is enforced for the cwd's HEAD, #3618)
  - monitor_dropped (informational, replaces monitor-registered): the PR was
    deliberately dropped from review-monitor, so not a registration gap (#3940)

Subcommands:
  verify                   Run all checks above, exit non-zero if any
                            required check fails.
  arm-automerge            Arm `gh pr merge --auto --squash` pinned to a
                            verified `--head-sha` (`--match-head-commit`)
                            with a bounded retry, reading `autoMergeRequest`
                            back instead of trusting gh's exit code (#2576,
                            #2581). Prints one JSON result object; consults
                            the pr.auto_merge seam itself and makes no gh
                            pr merge call when it is false or undeterminable.
                            With --require-ui-evidence it also refuses a PR
                            that changes UI files and has no screenshot or
                            video in its description (#3940).
  check-automerge-allowed  Print "true"/"false" for whether
                            .claude/project-config.yaml's pr.auto_merge
                            permits `gh pr merge --auto`: exit 0 allowed, 1
                            explicit pr.auto_merge: false, 2 undeterminable
                            (fail closed, #2581). The pr.auto_merge seam
                            ship-it.md and auto-dev-finalize.md shell out
                            to before arming auto-merge (#2046);
                            review-monitor.md and cw-session-watch/SKILL.md
                            call arm-automerge directly, which consults
                            the same seam.
  check-merge-allowed      Print "true"/"false" for whether a direct
                            `gh pr merge` is allowed: the main checkout's copy
                            and the one on the PR's base ref, never the file in
                            the given checkout. Same exit codes; 2 also means
                            leave the PR for a human.
  ci-hold                  set | status | release the per-worktree CI-evidence
                            hold (#3618): a marker in the worktree's git dir
                            that makes check-automerge-allowed and
                            arm-automerge withhold arming while the PR's
                            mapped CI checks are not yet proven green. The
                            hold is `stale` (ignored) only when the branch
                            differs or the recorded head is provably not an
                            ancestor of the target head; every unevaluable
                            case stays enforced (fail closed). Only
                            `ci-hold release` (or an empty-array `ci-hold
                            set`) loosens it.
  no-arm                   set | status | release a per-branch marker in the
                            repository's shared git dir that withholds
                            auto-merge for a run a person is guiding.
                            check-automerge-allowed enforces it for the
                            checked-out branch, arm-automerge and verify for
                            the PR's head branch. No pipeline step releases
                            it, `ci-hold release` included, and
                            check-merge-allowed does not read it.

Exit codes:
  0  all checks passed (arm-automerge: armed, or the PR is already MERGED)
  1  a required check failed (arm-automerge: arming failed after all retries, or
     refused with `changelog_merge_freeze`, `ui_evidence_missing`,
     `ui_evidence_unreadable`, `pr_base_unreadable` or, while a no-arm marker
     exists, `pr_head_unreadable` before any gh pr merge call);
     check-automerge-allowed: also a CI-evidence hold or a no-arm marker is
     enforced (prints "false", stderr names it; no new exit code); ci-hold
     release, no-arm set and no-arm release: the marker cannot be changed
  2  invocation error (not in a git repo, gh missing, etc.); also, for
     check-automerge-allowed and arm-automerge, an existing
     .claude/project-config.yaml whose pr.auto_merge cannot be determined
     (fail closed, #2581)
  3  arm-automerge only: refused because pr.auto_merge is false in the
     worktree, the main checkout or the PR's base ref, or because a CI-evidence
     hold is enforced for --head-sha, or because the PR's head branch has a
     no-arm marker (no gh pr merge call; `status: skipped`, the `detail` tells
     them apart)
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, cast
from urllib.parse import quote

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

# resolve(): an installed per-file symlink must still find the real utils/ dir.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from utils import merge_policy, ui_evidence
from utils.runtime_paths import review_monitor_script_path
from utils.ui_evidence import first_line

try:
    yaml: ModuleType | None = import_module("yaml")
except ImportError:  # pragma: no cover - downstream repo without PyYAML
    yaml = None


def _load_project_config_module() -> ModuleType | None:
    """Load the shared config reader from source or an installed package."""
    # An already-imported cw.project_config is the shared reader: re-executing
    # the same source file under another module name makes a second module
    # object, which under pytest-xdist drops coverage of the reader's bodies
    # (#2179). A fresh interpreter has no entry and takes the path load below.
    already = sys.modules.get("cw.project_config")
    if already is not None:
        return already
    source = Path(__file__).resolve().parents[2] / "src" / "cw" / "project_config.py"
    if source.exists():
        spec = importlib.util.spec_from_file_location("cw_project_config", source)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except ImportError:
                pass
            else:
                return module
    try:
        return import_module("cw.project_config")
    except ImportError:
        return None


_project_config = _load_project_config_module()


logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

PROTECTED_BRANCHES = {"main", "master"}
MONITOR_SCRIPT = review_monitor_script_path()
PROJECT_CONFIG_PATH = Path(".claude") / "project-config.yaml"
# The pr.auto_merge key path in project-config.yaml (#2046).
AUTOMERGE_SECTION = "pr"
AUTOMERGE_KEY = "auto_merge"
# gh `state` of a merged PR. Kept local (not imported from cw.gh) because this
# script runs under the shebang interpreter, where `cw` is not importable; a
# test pins it to cw.gh._GH_PR_STATE_MERGED so the two cannot drift.
PR_STATE_MERGED = "MERGED"
PR_STATE_OPEN = "OPEN"
# `completed[key].reason` review-monitor writes on `drop` (#3940). Local copy
# for the same reason as PR_STATE_MERGED; a test pins it to DROPPED_REASON.
MONITOR_DROPPED_REASON = "dropped"
# arm-automerge (#2576): 4 attempts with linear 3s/6s/9s backoff (18s worst case).
ARM_MAX_ATTEMPTS = 4
ARM_BACKOFF_SECONDS = 3.0
# Why: every cap of gh stderr and of cw-built refusal text redacts before the
# cut (_cap_gh_stderr), so a head cut cannot leave a partial secret prefix. The
# one recorded exception is gh_stderr[:room] in _conflict_refusal_text: its input
# already went through _cap_gh_stderr, so a further head cut exposes nothing.
GH_STDERR_LIMIT = 1000
# Local copy of cw._text._SECRET_PATTERNS: this script is installed standalone
# and cannot import cw. tests/test_prep_pr_finalize.py pins it against cw._text.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_[A-Za-z0-9]{36}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]+"),
    re.compile(r"(?<=[=:])[A-Za-z0-9_-]{32,}"),
    re.compile(r"(?i)\b(?:Authorization|token)\s*[:=]\s*\S+"),
)
_REDACTION_PLACEHOLDER = "<redacted>"

# Local copy of cw._text's secret-line withholding (#4043). A line that assigns a
# secret-named identifier, or the next non-blank line after a bare marker
# (`token:` then the value), is replaced before redaction and the cap. The
# assignment scan is linear. tests/test_prep_pr_finalize.py pins it against
# cw._text.withhold_secret_lines on the same inputs.
WITHHELD_LINE = "<source text withheld: looks like a secret assignment>"
_ASSIGNMENT_RE = re.compile(
    r"(?i)(?<![\w.\-])[\"']?([\w.\-]*[\w.])[\"']?\s*(?::\s*\w+\s*)?[:=]"
)
_SECRET_WORD_RE = re.compile(
    r"(?i)secret|passw(?:or)?d|token|api[_-]?key|private[_-]?key|credential"
)
_AWS_KEY_ID_RE = re.compile(r"\bA(?:KIA|SIA)[0-9A-Z]{16}\b")
_BEARER_RE = re.compile(r"(?i)bearer")


def _secret_assignments(line: str) -> list[re.Match[str]]:
    """Assignment matches on *line* whose identifier names a secret (cw._text copy)."""
    found: list[re.Match[str]] = []
    pos = 0
    while (match := _ASSIGNMENT_RE.search(line, pos)) is not None:
        if _SECRET_WORD_RE.search(match.group(1)):
            found.append(match)
            pos = match.end()
        else:
            pos = match.end(1)
    return found


def _looks_like_secret(line: str) -> bool:
    return bool(_secret_assignments(line) or _AWS_KEY_ID_RE.search(line))


def _awaits_value(line: str) -> bool:
    matches = _secret_assignments(line)
    if not matches:
        return False
    rest = line[matches[-1].end() :].strip()
    return rest == "" or _BEARER_RE.fullmatch(rest) is not None


def _withhold_secret_lines(text: str) -> str:
    """Withhold secret lines of *text*, and the value after a bare marker."""
    out: list[str] = []
    owed = False
    for line in text.splitlines():
        if not line.strip():
            out.append(line)
            continue
        probe = line.replace('\\"', '"')
        secret = _looks_like_secret(probe)
        if owed or secret:
            out.append(WITHHELD_LINE)
            owed = secret and _awaits_value(probe)
        else:
            out.append(line)
    return "\n".join(out)


def _redact_secrets(text: str) -> str:
    """Replace known secret shapes in *text* (local copy of ``cw._text.redact``)."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_REDACTION_PLACEHOLDER, text)
    return text


def _cap_gh_stderr(text: str) -> str:
    """Withhold, redact, then cut to ``GH_STDERR_LIMIT``: every step before the cut."""
    return _redact_secrets(_withhold_secret_lines(text))[:GH_STDERR_LIMIT]


def _cap_refusal(prefix: str, text: str) -> str:
    """:func:`_cap_gh_stderr` for a refusal line that starts ``<prefix>: ``.

    Callers route on the prefix, and the scanner withholds whole lines, so only
    the text after the prefix, which carries the external cause, goes through it.
    """
    head = f"{prefix}: "
    return (head + _cap_gh_stderr(text.removeprefix(head)))[:GH_STDERR_LIMIT]


EXIT_ARM_DISALLOWED = 3
ARM_STATUS_ARMED = "armed"
ARM_STATUS_MERGED = "merged"
ARM_STATUS_FAILED = "failed"
ARM_STATUS_SKIPPED = "skipped"
# ready (RFC 0016 R11, #2943): an adopted draft PR flipped before arming.
READY_STATUS_READY = "ready"
READY_STATUS_ALREADY = "already_ready"
READY_STATUS_FAILED = "failed"
# arm-automerge --head-sha (#2581): a full SHA only, never a branch or prefix.
_FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
# arm-automerge merge-time CHANGELOG freeze guard (#3190, Layer B): the
# refusal prefix every caller keys on, and the bound on its fetch and script.
MERGE_FREEZE_PREFIX = "changelog_merge_freeze"
MERGE_FREEZE_TIMEOUT_SECONDS = 30.0
# arm-automerge conflict diagnosis (#3861): after a failed arm, a PR GitHub
# reports CONFLICTING or DIRTY gets this prefix. The text claims only what
# `gh pr view` showed and calls the conflict the likely cause, never certain.
PR_CONFLICTING_PREFIX = "pr_conflicting"
_CONFLICT_STATES: frozenset[str] = frozenset({"CONFLICTING", "DIRTY"})
# arm-automerge base guard (#3985, the Claude lane of the reuse gap): the PR's
# live baseRefName must equal --expect-base before any gh pr merge call. A
# mismatch and an unreadable base each refuse with their own prefix.
BASE_MISMATCH_PREFIX = "pr_base_mismatch"
BASE_UNREADABLE_PREFIX = "pr_base_unreadable"
# The arm could not read the PR's head branch while a no-arm marker exists.
HEAD_UNREADABLE_PREFIX = "pr_head_unreadable"
MERGE_FREEZE_SCRIPT = Path(".claude") / "scripts" / "check_changelog_frozen.py"
MERGE_FREEZE_CHANGELOG = "CHANGELOG.md"
_FREEZE_VIOLATION_RC = 1


# --- Data Models ---


@dataclass
class CheckResult:
    """Result of a single validation check."""

    name: str
    passed: bool
    detail: str = ""
    required: bool = True


@dataclass
class ShipSummary:
    """Structured ship summary."""

    status: str = "unknown"  # ok | failed
    branch: str = ""
    head_sha: str = ""
    origin_sha: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    pr_head_sha: str = ""
    pr_state: str = ""
    pr_title: str = ""
    automerge_enabled: bool = False
    automerge_method: str = ""
    monitor_registered: bool = False
    files_changed: int = 0
    additions: int = 0
    deletions: int = 0
    checks: list[CheckResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class ArmResult:
    """Structured result of an arm-automerge run (#2576)."""

    pr_number: int
    max_attempts: int
    status: str = ARM_STATUS_FAILED  # armed | merged | failed | skipped
    attempts: int = 0  # `gh pr merge` calls actually made
    pr_state: str = ""
    gh_exit_code: int | None = None
    gh_stderr: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# --- Shell helpers ---


def _git_env() -> dict[str, str]:
    """``os.environ`` without ``GIT_*``, for every git launch here (#3078).

    Run inside a git hook, the inherited ``GIT_DIR``/``GIT_WORK_TREE``/
    ``GIT_INDEX_FILE`` would point git at the hook's repository instead of the
    one this script was aimed at. Same rule as ``cw._git.git_clean_env``; a
    local copy because this script must not import ``cw``.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def run(
    cmd: list[str],
    check: bool = False,
    capture: bool = True,
    *,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a shell command. Default: capture, do not raise, inherit cwd.

    A ``git`` command gets ``os.environ`` without ``GIT_*`` (:func:`_git_env`);
    everything else inherits the environment unchanged.
    """
    return subprocess.run(
        cmd,
        check=check,
        capture_output=capture,
        text=True,
        cwd=cwd,
        env=_git_env() if cmd[:1] == ["git"] else None,
    )


def git(*args: str) -> str:
    """Run a git command, return stripped stdout. Returns empty string on failure."""
    result = run(["git", *args])
    return result.stdout.strip() if result.returncode == 0 else ""


# --- Checks ---


def detect_branch() -> str:
    branch = git("branch", "--show-current")
    if not branch:
        sys.stderr.write("ERROR: not on a branch (detached HEAD?)\n")
        sys.exit(2)
    return branch


def check_not_protected(branch: str, _summary: ShipSummary) -> CheckResult:
    if branch in PROTECTED_BRANCHES:
        return CheckResult(
            name="not-protected-branch",
            passed=False,
            detail=(
                f"on protected branch '{branch}'"
                " — finalize must run from a feature branch"
            ),
        )
    return CheckResult(name="not-protected-branch", passed=True, detail=branch)


def check_branch_pushed(branch: str, summary: ShipSummary) -> CheckResult:
    summary.head_sha = git("rev-parse", "HEAD")
    summary.origin_sha = git("rev-parse", f"origin/{branch}")

    if not summary.origin_sha:
        return CheckResult(
            name="branch-pushed",
            passed=False,
            detail=f"origin/{branch} does not exist — branch was never pushed",
        )
    if summary.origin_sha != summary.head_sha:
        return CheckResult(
            name="branch-pushed",
            passed=False,
            detail=(
                f"origin/{branch} SHA ({summary.origin_sha[:8]}) does not match "
                f"local HEAD ({summary.head_sha[:8]}) — push is stale"
            ),
        )
    return CheckResult(name="branch-pushed", passed=True, detail=summary.head_sha[:8])


def check_pr_exists(_branch: str, summary: ShipSummary) -> CheckResult:
    fields = "number,url,headRefOid,state,title,autoMergeRequest"
    result = run(["gh", "pr", "view", "--json", fields])
    if result.returncode != 0:
        return CheckResult(
            name="pr-exists",
            passed=False,
            detail=(
                "no PR found for current branch — `gh pr view` failed "
                f"(stderr: {result.stderr.strip()[:200]})"
            ),
        )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        return CheckResult(
            name="pr-exists",
            passed=False,
            detail=f"could not parse `gh pr view` output: {e}",
        )

    summary.pr_number = data.get("number")
    summary.pr_url = data.get("url", "")
    summary.pr_head_sha = data.get("headRefOid", "")
    summary.pr_state = data.get("state", "")
    summary.pr_title = data.get("title", "")
    auto_merge = data.get("autoMergeRequest")
    if auto_merge:
        summary.automerge_enabled = True
        summary.automerge_method = auto_merge.get("mergeMethod", "")

    return CheckResult(name="pr-exists", passed=True, detail=f"#{summary.pr_number}")


def check_pr_sha_matches(summary: ShipSummary) -> CheckResult:
    if not summary.pr_head_sha:
        return CheckResult(
            name="pr-sha-matches",
            passed=False,
            detail="PR head SHA missing from response",
        )
    if summary.pr_head_sha != summary.head_sha:
        return CheckResult(
            name="pr-sha-matches",
            passed=False,
            detail=(
                f"PR head ({summary.pr_head_sha[:8]}) does not match "
                f"local HEAD ({summary.head_sha[:8]}) — push and PR are out of sync"
            ),
        )
    return CheckResult(
        name="pr-sha-matches", passed=True, detail=summary.pr_head_sha[:8]
    )


def resolve_project_config_auto_merge(
    config_path: Path = PROJECT_CONFIG_PATH,
) -> bool | None:
    """Read pr.auto_merge from .claude/project-config.yaml, or None on any failure.

    Mirrors cw.tracker.load_project_config_dict's safe-degrade shape (absent
    file, unparseable YAML, non-dict root, absent/non-bool key -> None) via
    the shared project-config reader. If neither the checked-out source tree
    nor an installed cw package is available, `pr.auto_merge` is read
    directly from `config_path` (PyYAML is already confirmed importable at
    that point) rather than silently treated as unknown (#2373, follow-up to
    #2046).
    """
    if yaml is None:
        return None
    project_config = _project_config or _load_project_config_module()
    root = config_path.parent.parent
    if project_config is not None and root / PROJECT_CONFIG_PATH == config_path:
        raw = project_config.load_project_config_dict(root, yaml_module=yaml)
    elif config_path.exists():
        # Shared cw.project_config module unavailable (neither the source
        # tree nor an installed cw package loaded), or config_path doesn't
        # have the shape the shared reader's root-based lookup assumes
        # (#2373, follow-up to #2046's fail-open). PyYAML is confirmed
        # importable at this point (see the `yaml is None` guard above), so
        # read config_path directly instead of silently reporting "unknown".
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return None
    else:
        return None
    if not isinstance(raw, dict):
        return None
    pr_block = raw.get(AUTOMERGE_SECTION)
    if not isinstance(pr_block, dict):
        return None
    auto_merge = pr_block.get(AUTOMERGE_KEY)
    return auto_merge if isinstance(auto_merge, bool) else None


# One canonical line shape, read without PyYAML. fullmatch only, so `true#x`
# (no space before `#`) is not a trailing comment and refuses.
_TRAILING_COMMENT = r"(?:[ ]+#.*)?[ ]*"
_AUTOMERGE_LINE_RE = re.compile(
    rf"[ ]+{AUTOMERGE_KEY}:[ ]+"
    rf"(?P<value>true|True|TRUE|false|False|FALSE){_TRAILING_COMMENT}"
)
_PR_SECTION_RE = re.compile(rf"{AUTOMERGE_SECTION}:{_TRAILING_COMMENT}")
NO_YAML_REASON = "PyYAML unavailable and pr.auto_merge could not be read without it"
UNDETERMINABLE_TEMPLATE = (
    "cannot determine pr.auto_merge ({reason}); "
    "refusing to arm auto-merge (fail closed, #2046/#2581)"
)
MERGE_UNDETERMINABLE_TEMPLATE = (
    "cannot determine pr.auto_merge ({reason}); leave the PR for a human (fail closed)"
)
WORKTREE_SOURCE = "worktree config"
DECLARED_FALSE_TEMPLATE = "pr.auto_merge: false declared in {source}"
WORKTREE_FALSE_DETAIL = (
    "pr.auto_merge: false in .claude/project-config.yaml (#2046) -- no gh call made"
)
NO_PR_CONTEXT_INFO = (
    "info: default branch not determined (no PR for this checkout); "
    "to set it: git remote set-head origin -a"
)
VETO_VERIFY_WARNING_TEMPLATE = (
    DECLARED_FALSE_TEMPLATE + " — automerge-enabled and monitor-registered "
    "treated as optional, not required"
)
MONITOR_DOWNGRADE_WARNING = (
    "pr.auto_merge: false in .claude/project-config.yaml — "
    "monitor-registered check treated as optional, not required (#3548)"
)


@dataclass(frozen=True)
class AutomergeGate:
    """Verdict of the pr.auto_merge seam; `reason` is set only when undeterminable."""

    allowed: bool
    reason: str | None
    # Which copy declared the explicit `false`; "" when allowed or undeterminable.
    source: str = ""


_GATE_ALLOWED = AutomergeGate(allowed=True, reason=None)


def _gate_refused(reason: str) -> AutomergeGate:
    return AutomergeGate(allowed=False, reason=reason)


def _gate_from_pr_block(
    pr_block: dict[object, object], config_path: Path | str
) -> AutomergeGate:
    """Absent key allows; a bool decides; anything else refuses."""
    if AUTOMERGE_KEY not in pr_block:
        return _GATE_ALLOWED
    value = pr_block[AUTOMERGE_KEY]
    if isinstance(value, bool):
        return AutomergeGate(allowed=value, reason=None)
    return _gate_refused(f"pr.auto_merge in {config_path} is not a boolean: {value!r}")


def _gate_from_parsed(raw: object, config_path: Path | str) -> AutomergeGate:
    """Gate verdict for a parsed YAML document (None is an empty file)."""
    if raw is None:
        return _GATE_ALLOWED
    if not isinstance(raw, dict):
        return _gate_refused(f"{config_path} is not a YAML mapping")
    pr_block = raw.get(AUTOMERGE_SECTION)
    if pr_block is None:
        return _GATE_ALLOWED
    if not isinstance(pr_block, dict):
        return _gate_refused(f"{AUTOMERGE_SECTION} in {config_path} is not a mapping")
    return _gate_from_pr_block(pr_block, config_path)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parent_is_pr_section(lines: list[str], index: int) -> bool:
    """True when the nearest less-indented line above ``index`` is ``pr:``."""
    indent = _indent(lines[index])
    for line in reversed(lines[:index]):
        if _indent(line) < indent:
            return _PR_SECTION_RE.fullmatch(line) is not None
    return False


def _scan_automerge_gate(text: str) -> AutomergeGate:
    """Read pr.auto_merge without PyYAML; any non-canonical shape refuses."""
    lines = [
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    hits = [index for index, line in enumerate(lines) if AUTOMERGE_KEY in line]
    if not hits:
        return _GATE_ALLOWED
    match = _AUTOMERGE_LINE_RE.fullmatch(lines[hits[0]]) if len(hits) == 1 else None
    if match is None or not _parent_is_pr_section(lines, hits[0]):
        return _gate_refused(NO_YAML_REASON)
    return AutomergeGate(allowed=match["value"].lower() == "true", reason=None)


def _gate_from_text(text: str, config_path: Path | str) -> AutomergeGate:
    """Gate verdict for one config copy's text; `config_path` names it in reasons."""
    if yaml is None:
        return _scan_automerge_gate(text)
    try:
        raw = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        return _gate_refused(f"invalid YAML in {config_path}")
    return _gate_from_parsed(raw, config_path)


def read_automerge_gate(config_path: Path = PROJECT_CONFIG_PATH) -> AutomergeGate:
    """Fail-closed pr.auto_merge verdict for `config_path` (#2581).

    A missing file allows. Any other read failure, unparseable YAML or
    wrong-shaped value refuses with a single-line reason. Without PyYAML a
    dependency-free scan reads only the canonical `pr:` / `auto_merge:` shape.
    """
    try:
        text = config_path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return _GATE_ALLOWED
    except (OSError, ValueError) as err:
        return _gate_refused(f"cannot read {config_path}: {err}")
    return _gate_from_text(text, config_path)


def automerge_allowed(config_path: Path = PROJECT_CONFIG_PATH) -> bool:
    """True unless pr.auto_merge is explicitly false or cannot be determined.

    Fail closed for an existing config (#2581); a missing config file is
    allowed. Thin wrapper over read_automerge_gate; ship-it.md and
    auto-dev-finalize.md reach the same verdict through check-automerge-allowed
    (#2046), and review-monitor.md and cw-session-watch/SKILL.md through
    arm-automerge, which consults the same seam.
    """
    return read_automerge_gate(config_path).allowed


def resolve_effective_automerge_required(
    base_required: bool, veto_source: str | None = None, pr_branch: str | None = None
) -> bool:
    """Downgrade a caller's --require-automerge when pr.auto_merge is false.

    pr.auto_merge: false in .claude/project-config.yaml means this repo has
    declared it cannot rely on `gh pr merge --auto` (commonly: no branch
    protection to gate a pending merge on, so the command merges
    immediately instead of arming one). Treating the resulting
    automerge-enabled failure as required led headless /prep-pr Step 9 to
    retry `gh pr merge --auto`, forcing an unreviewed, CI-unconfirmed merge
    (#2046). Any other config state (absent file/key, auto_merge: true,
    unparseable YAML, no PyYAML) leaves the caller's own flag untouched.
    It deliberately does not use the fail-closed read_automerge_gate: verify
    must never downgrade --require-automerge on a config it cannot read
    (#2581).
    """
    return _required_unless_automerge_disabled(base_required, veto_source, pr_branch)


def resolve_effective_monitor_required(
    base_required: bool, veto_source: str | None = None, pr_branch: str | None = None
) -> bool:
    """Downgrade a caller's --require-monitor when pr.auto_merge is false.

    A repo with pr.auto_merge: false never hands PRs to /review-monitor, so no
    monitor is ever registered. Requiring one regressed finalize Step 4c rows
    to IMPL, which cannot register a monitor (#3548). Any config state other
    than an explicit false (absent file/key, auto_merge: true, unparseable
    YAML, no PyYAML) keeps the caller's own flag, and the fail-closed
    read_automerge_gate is deliberately not used, as for
    resolve_effective_automerge_required.
    """
    return _required_unless_automerge_disabled(base_required, veto_source, pr_branch)


def _required_unless_automerge_disabled(
    base_required: bool, veto_source: str | None = None, pr_branch: str | None = None
) -> bool:
    """False when not required, or when something deliberately withholds arming.

    That is an explicit pr.auto_merge: false, an enforced CI hold, or a no-arm
    marker on ``pr_branch``, the PR's head branch.

    ``veto_source`` names the main-checkout or base-ref copy that declares
    ``false`` (:func:`_veto_source`), when the caller looked.

    A CI-evidence hold enforced for the cwd's HEAD (#3618) means the PR was
    deliberately left unarmed, so requiring auto-merge or a monitor would
    fail the very state the hold creates.
    """
    if not base_required:
        return False
    if resolve_project_config_auto_merge() is False or veto_source is not None:
        return False
    if _cwd_enforced_hold() is not None:
        return False
    return _verify_no_arm_text(pr_branch) is None


def check_automerge(summary: ShipSummary, required: bool) -> CheckResult:
    """Pass when auto-merge is armed, or the PR is already MERGED.

    A synchronous squash-merge flow (a repo with no required status checks)
    leaves the PR MERGED with `autoMergeRequest` null; a merged PR satisfies
    the intent of the check. A CLOSED-unmerged or un-armed OPEN PR still
    fails (#2163).
    """
    if summary.automerge_enabled:
        return CheckResult(
            name="automerge-enabled",
            passed=True,
            detail=summary.automerge_method or "enabled",
            required=required,
        )
    if summary.pr_state == PR_STATE_MERGED:
        return CheckResult(
            name="automerge-enabled",
            passed=True,
            detail="PR already merged — auto-merge not needed",
            required=required,
        )
    return CheckResult(
        name="automerge-enabled",
        passed=False,
        detail="auto-merge is not enabled on the PR",
        required=required,
    )


def _was_dropped(state: object, key: str) -> bool:
    """True when review-monitor's completed map records ``key`` as dropped (#3940)."""
    completed = state.get("completed") if isinstance(state, dict) else None
    entry = completed.get(key) if isinstance(completed, dict) else None
    return isinstance(entry, dict) and entry.get("reason") == MONITOR_DROPPED_REASON


def check_monitor_registered(summary: ShipSummary, required: bool) -> CheckResult:
    if not MONITOR_SCRIPT.exists():
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail=f"{MONITOR_SCRIPT} not found",
            required=required,
        )
    if summary.pr_number is None:
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail="no PR number to check monitor against",
            required=required,
        )
    repo_result = run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
    )
    repo = repo_result.stdout.strip()
    if repo_result.returncode != 0 or not repo:
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail=f"could not resolve repo via gh: {repo_result.stderr.strip()[:200]}",
            required=required,
        )
    try:
        result = run(
            [sys.executable, str(MONITOR_SCRIPT), "status", "--repo", repo, "--json"]
        )
    except OSError as e:
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail=f"could not invoke review_monitor.py: {e}",
            required=required,
        )
    if result.returncode != 0:
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail=(
                f"review_monitor.py status returned {result.returncode}: "
                f"{result.stderr.strip()[:200]}"
            ),
            required=required,
        )
    try:
        state = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail=f"could not parse review_monitor.py status output: {e}",
            required=required,
        )
    monitored = state.get("monitored", {}) if isinstance(state, dict) else {}
    key = f"{repo}#{summary.pr_number}"
    if key not in monitored:
        if _was_dropped(state, key):
            return CheckResult(
                name="monitor_dropped",
                passed=True,
                detail=(
                    f"PR {key} was dropped from review-monitor on purpose; "
                    "not a registration gap, do not re-register it"
                ),
                required=False,
            )
        return CheckResult(
            name="monitor-registered",
            passed=False,
            detail=f"PR {key} not found in monitored state",
            required=required,
        )
    summary.monitor_registered = True
    return CheckResult(
        name="monitor-registered",
        passed=True,
        detail="registered",
        required=required,
    )


def _read_back_automerge(
    pr_number: int, *, cwd: Path | None = None
) -> tuple[str, bool, str]:
    """Read `state` and `autoMergeRequest` back from gh, run in ``cwd``.

    Returns ``(state, armed, error)``. Any read failure (non-zero exit, bad
    JSON, non-object payload) is reported as not armed with ``error`` set and
    ``state`` empty, so the caller treats it like any other un-armed read.
    """
    result = run(
        ["gh", "pr", "view", str(pr_number), "--json", "state,autoMergeRequest"],
        cwd=cwd,
    )
    if result.returncode != 0:
        error = result.stderr.strip() or f"gh pr view exited {result.returncode}"
        return "", False, error
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        return "", False, f"could not parse gh pr view output: {e}"
    if not isinstance(data, dict):
        return "", False, "gh pr view output was not a JSON object"
    state = data.get("state")
    return (
        state if isinstance(state, str) else "",
        bool(data.get("autoMergeRequest")),
        "",
    )


def _poll_armed(result: ArmResult, *, cwd: Path | None = None) -> tuple[bool, str]:
    """Read back the PR; record success on `result` when armed or MERGED.

    Returns ``(done, read_error)``. A non-null `autoMergeRequest` or a MERGED
    state is success regardless of how the preceding `gh pr merge` exited.
    """
    state, armed, error = _read_back_automerge(result.pr_number, cwd=cwd)
    if state:
        result.pr_state = state
    if state == PR_STATE_MERGED:
        result.status = ARM_STATUS_MERGED
        result.detail = "PR already merged -- auto-merge not needed"
        return True, ""
    if armed:
        result.status = ARM_STATUS_ARMED
        result.detail = "autoMergeRequest read back non-null"
        return True, ""
    return False, error


def _finish_failed(result: ArmResult, read_error: str) -> ArmResult:
    """Fill in the failure detail once every attempt has been spent."""
    result.status = ARM_STATUS_FAILED
    if result.gh_exit_code == 0:
        if read_error:
            result.gh_stderr = _cap_gh_stderr(read_error)
            result.detail = (
                "gh pr merge exited 0 but the autoMergeRequest read-back failed"
            )
        else:
            result.detail = (
                "gh pr merge exited 0 but autoMergeRequest read back null (#1140)"
            )
    else:
        result.detail = f"gh pr merge --auto exited {result.gh_exit_code}"
        if read_error:
            result.detail += f"; read-back failed: {read_error}"
    return result


def arm_automerge(
    pr_number: int,
    *,
    head_sha: str,
    attempts: int = ARM_MAX_ATTEMPTS,
    backoff_seconds: float = ARM_BACKOFF_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    cwd: Path | None = None,
    before_arm: Callable[[], ArmResult | None] | None = None,
) -> ArmResult:
    """Arm auto-merge with bounded retry, trusting the read-back over gh's exit.

    Each iteration reads the PR first, so an already-armed (or MERGED) PR is a
    no-op success and a retry after a stale read never re-arms needlessly.
    After a `gh pr merge --auto --squash` it reads back again: a non-null
    `autoMergeRequest` or MERGED state is success even when gh exited
    non-zero ("already queued"), while exit 0 with a null read-back is a
    failure to retry (#1140). Sleeps ``backoff_seconds * n`` after the n-th
    failed attempt, never after the last one. Every gh call runs in ``cwd`` (the
    process cwd when ``None``) so gh acts on the repo the caller named.

    The arm is pinned to ``head_sha`` with ``--match-head-commit``, tying it
    to the verified SHA at arm time (closing the verify-to-arm window). The
    pin applies only to arms this call issues: an already-armed or MERGED PR
    is a no-op success and is not re-pinned.

    ``before_arm`` is a guard run at most once, after the first read-back finds
    the PR neither armed nor MERGED and before the first `gh pr merge` (#3329).
    A non-``None`` return is a refusal: it is returned unchanged and no merge
    is attempted. An already-armed or MERGED PR never runs it, and retries do
    not re-run it.
    """
    result = ArmResult(pr_number=pr_number, max_attempts=attempts)
    guard = before_arm
    merge_cmd = [
        "gh",
        "pr",
        "merge",
        str(pr_number),
        "--auto",
        "--squash",
        "--match-head-commit",
        head_sha,
    ]
    while True:
        done, read_error = _poll_armed(result, cwd=cwd)
        if done:
            return result
        if result.attempts >= attempts:
            return _finish_failed(result, read_error)
        if guard is not None:
            refusal = guard()
            guard = None
            if refusal is not None:
                return refusal
        merge = run(merge_cmd, cwd=cwd)
        result.attempts += 1
        result.gh_exit_code = merge.returncode
        result.gh_stderr = _cap_gh_stderr(merge.stderr.strip())
        done, read_error = _poll_armed(result, cwd=cwd)
        if done:
            return result
        if result.attempts < attempts:
            sleep(backoff_seconds * result.attempts)


def collect_diff_stats(summary: ShipSummary, base: str) -> None:
    """Best-effort diff metrics vs base branch. Non-fatal if base is unknown."""
    base_ref = f"origin/{base}"
    merge_base = git("merge-base", base_ref, "HEAD")
    if not merge_base:
        summary.warnings.append(f"could not compute merge-base against {base_ref}")
        return
    numstat = git("diff", "--numstat", f"{merge_base}...HEAD")
    if not numstat:
        return
    files = 0
    adds = 0
    dels = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        try:
            adds += int(parts[0]) if parts[0] != "-" else 0
            dels += int(parts[1]) if parts[1] != "-" else 0
        except ValueError:
            continue
    summary.files_changed = files
    summary.additions = adds
    summary.deletions = dels


# --- Output ---


def render_markdown(summary: ShipSummary) -> str:
    lines = ["## Ship Summary", ""]
    if summary.status == "ok":
        lines.append("**Status:** OK")
    else:
        lines.append("**Status:** FAILED")
    lines.append("")

    if summary.pr_number is not None:
        lines.append(
            f"- **PR:** [#{summary.pr_number}]({summary.pr_url}) — {summary.pr_title}"
        )
        lines.append(f"- **State:** {summary.pr_state}")
    else:
        lines.append("- **PR:** (none — see failed checks below)")
    lines.append(f"- **Branch:** `{summary.branch}` @ `{summary.head_sha[:8]}`")
    if summary.origin_sha:
        lines.append(
            f"- **Origin SHA:** `{summary.origin_sha[:8]}`"
            f" (matches HEAD: {summary.origin_sha == summary.head_sha})"
        )
    if summary.automerge_enabled:
        auto_merge_text = f"enabled ({summary.automerge_method})"
    elif summary.pr_state == PR_STATE_MERGED:
        auto_merge_text = "n/a (PR already merged)"
    else:
        auto_merge_text = "disabled"
    lines.append("- **Auto-merge:** " + auto_merge_text)
    if any(c.name == "monitor_dropped" for c in summary.checks):
        monitor_text = "dropped (deliberately excluded)"
    else:
        monitor_text = "registered" if summary.monitor_registered else "not registered"
    lines.append("- **Monitor:** " + monitor_text)
    if summary.files_changed:
        lines.append(
            f"- **Diff:** {summary.files_changed} files,"
            f" +{summary.additions} / -{summary.deletions}"
        )

    lines.append("")
    lines.append("### Checks")
    for check in summary.checks:
        marker = "✓" if check.passed else ("✗" if check.required else "○")
        req = "" if check.required else " (optional)"
        detail = f" — {check.detail}" if check.detail else ""
        lines.append(f"- {marker} `{check.name}`{req}{detail}")

    if summary.warnings:
        lines.append("")
        lines.append("### Warnings")
        lines.extend(f"- {w}" for w in summary.warnings)

    return "\n".join(lines) + "\n"


# --- Main ---


def cmd_verify(args: argparse.Namespace) -> int:
    if not shutil.which("gh"):
        sys.stderr.write("ERROR: `gh` CLI not found on PATH\n")
        return 2
    if not Path(".git").exists() and not git("rev-parse", "--git-dir"):
        sys.stderr.write("ERROR: not in a git repository\n")
        return 2

    summary = ShipSummary()
    summary.branch = args.branch or detect_branch()

    summary.checks.append(check_not_protected(summary.branch, summary))
    summary.checks.append(check_branch_pushed(summary.branch, summary))

    pr_check = check_pr_exists(summary.branch, summary)
    summary.checks.append(pr_check)

    # After check_pr_exists: the PR number names the base ref to read.
    veto_source = (
        _veto_source(summary.pr_number)
        if args.require_automerge or args.require_monitor
        else None
    )
    effective_require_automerge = resolve_effective_automerge_required(
        args.require_automerge, veto_source, summary.branch
    )
    effective_require_monitor = resolve_effective_monitor_required(
        args.require_monitor, veto_source, summary.branch
    )
    # A veto outside the cwd's config, the hold and no-arm word their own warning.
    other_warning = (
        VETO_VERIFY_WARNING_TEMPLATE.format(source=veto_source)
        if veto_source is not None
        else _hold_downgrade_warning(
            downgraded=effective_require_automerge != args.require_automerge
            or effective_require_monitor != args.require_monitor,
            pr_branch=summary.branch,
        )
    )
    if effective_require_automerge != args.require_automerge:
        summary.warnings.append(
            other_warning
            or "pr.auto_merge: false in .claude/project-config.yaml — "
            "automerge-enabled check treated as optional, not required (#2046)"
        )
    elif yaml is None and PROJECT_CONFIG_PATH.exists():
        summary.warnings.append(
            "could not read pr.auto_merge: PyYAML unavailable; "
            "treating auto-merge as required"
        )

    if effective_require_monitor != args.require_monitor:
        warning = other_warning or MONITOR_DOWNGRADE_WARNING
        if warning not in summary.warnings:
            summary.warnings.append(warning)

    if pr_check.passed:
        summary.checks.append(check_pr_sha_matches(summary))
        summary.checks.append(
            check_automerge(summary, required=effective_require_automerge)
        )
        summary.checks.append(
            check_monitor_registered(summary, required=effective_require_monitor)
        )
    else:
        # No PR means downstream checks are all skipped/failed.
        for name, required in [
            ("pr-sha-matches", True),
            ("automerge-enabled", effective_require_automerge),
            ("monitor-registered", effective_require_monitor),
        ]:
            summary.checks.append(
                CheckResult(
                    name=name, passed=False, detail="skipped — no PR", required=required
                )
            )

    collect_diff_stats(summary, args.base)

    failed_required = [c for c in summary.checks if c.required and not c.passed]
    summary.status = "failed" if failed_required else "ok"

    if args.json:
        print(json.dumps(summary.to_dict(), indent=2))
    else:
        sys.stdout.write(render_markdown(summary))

    return 1 if failed_required else 0


def _veto_source(pr_number: int | None) -> str | None:
    """The main-checkout or base-ref copy that declares ``false``, for ``verify``.

    None when the cwd's own config already says ``false`` (that keeps its own
    warning), when no copy says so, and when a copy cannot be read: ``verify``
    never downgrades on evidence it does not have.
    """
    if resolve_project_config_auto_merge() is False:
        return None
    repo = _cwd_toplevel()
    if repo is None:
        return None
    gate = _main_checkout_gate(repo)
    if gate.allowed and pr_number is not None and _origin_error(repo) is None:
        base, _reason = _base_for_pr(pr_number, repo)
        gate = _base_ref_gate(repo, base) if base else gate
    return gate.source or None


def _hold_downgrade_warning(
    *, downgraded: bool, pr_branch: str | None = None
) -> str | None:
    """The verify warning when a hold or a no-arm marker caused a downgrade.

    ``None`` when nothing was downgraded or ``pr.auto_merge: false`` explains
    it (that config warning keeps precedence and never mentions the hold).
    """
    if not downgraded or resolve_project_config_auto_merge() is False:
        return None
    repo = _cwd_toplevel()
    if repo is None:
        return None
    head = _local_head(repo)
    if _enforced_hold(repo, head) is None:
        return _verify_no_arm_text(pr_branch)
    return HOLD_VERIFY_WARNING_TEMPLATE.format(sha8=_sha8(head))


def _invocation_error(message: str) -> int:
    """Write ``ERROR: <message>`` to stderr and return exit 2 (invocation error)."""
    sys.stderr.write(f"ERROR: {message}\n")
    return 2


def _refuse_undeterminable(reason: str) -> int:
    """Exit 2 for a config whose pr.auto_merge cannot be determined (#2581)."""
    return _invocation_error(UNDETERMINABLE_TEMPLATE.format(reason=reason))


def _git_toplevel(path: Path) -> Path | None:
    """The git toplevel containing ``path``, or None when it is not in a work tree."""
    toplevel = git("-C", str(path), "rev-parse", "--show-toplevel")
    return Path(toplevel) if toplevel else None


def _normalize_repo_path(repo_path: Path) -> tuple[Path | None, str]:
    """Resolve an explicit --repo-path to its git toplevel.

    Returns ``(root, "")`` or ``(None, error)``.
    """
    if not repo_path.is_dir():
        return None, f"--repo-path is not a directory: {repo_path}"
    toplevel = _git_toplevel(repo_path)
    if toplevel is None:
        return None, f"--repo-path is not inside a git work tree: {repo_path}"
    return toplevel, ""


# --- CI-evidence hold (#3618) ---

CI_HOLD_FILENAME = "cw-ci-evidence-hold.json"
HOLD_NONE = "none"
HOLD_ACTIVE = "active"
HOLD_STALE = "stale"
HOLD_CORRUPT = "corrupt"
_HOLD_KEYS = ("head", "branch", "base", "gates", "recorded")
# `git merge-base --is-ancestor` exits 0 for an ancestor and exactly 1 for a
# non-ancestor; anything else (128 for an unknown object, ...) cannot say.
_ANCESTOR_RC = 0
_NOT_ANCESTOR_RC = 1
HOLD_WITHHELD_TEMPLATE = (
    "ci-evidence hold active for head {sha8}: mapped CI checks are not yet proven "
    "green, so arming is withheld. This is a deliberate wait released by cw "
    "dev-queue requeue, not a pr.auto_merge opt-out."
)
HOLD_ARM_DETAIL_TEMPLATE = (
    "ci-evidence hold active for head {sha8} -- no gh call made; released by cw "
    "dev-queue requeue, not a pr.auto_merge opt-out."
)
HOLD_UNDO_TEMPLATE = ' Manual undo: "$FINALIZE" ci-hold release --repo-path {repo}'
HOLD_VERIFY_WARNING_TEMPLATE = (
    "ci-evidence hold active for head {sha8} — automerge-enabled and "
    "monitor-registered treated as optional while mapped CI checks are pending"
)
HOLD_UNKNOWN_SHA8 = "unknown"


class HoldState(NamedTuple):
    """The hold's verdict for one repo and target head.

    ``evaluated`` is False exactly when the state was reached fail-closed:
    ``corrupt``, or ``active`` because the ancestry, the target head or the
    current branch could not be evaluated. ``record`` is the parsed marker
    (``None`` for ``none`` and ``corrupt``).
    """

    state: str
    evaluated: bool
    record: dict[str, object] | None = None

    @property
    def enforced(self) -> bool:
        return self.state in (HOLD_ACTIVE, HOLD_CORRUPT)


def _hold_git(repo: Path, *args: str) -> str:
    """Stripped stdout of ``git -C <repo> <args>``, or "" on failure or timeout.

    Bounded through :func:`_bounded` (30 s), so a hung git reads as "cannot say"
    and the hold stays in force. ``run()`` and ``git()`` are left unchanged.
    """
    try:
        proc = _bounded(["git", "-C", str(repo), *args], cwd=repo)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _hold_marker_path(repo: Path) -> Path | None:
    """The per-worktree marker path, anchored at *repo* when git prints it relative.

    Same resolution as ``cw.codex_fix_loop.cycle_restore`` uses for its lock;
    ``None`` when git cannot resolve it.
    """
    out = _hold_git(repo, "rev-parse", "--git-path", CI_HOLD_FILENAME)
    if not out:
        return None
    path = Path(out)
    return path if path.is_absolute() else repo / path


def _unresolvable_marker_state(repo: Path) -> HoldState:
    """An unresolvable marker path: ``corrupt`` in a work tree, else ``none``."""
    if _hold_git(repo, "rev-parse", "--is-inside-work-tree") == "true":
        return HoldState(HOLD_CORRUPT, False)
    return HoldState(HOLD_NONE, True)


def _parse_hold_marker(text: str) -> dict[str, object] | None:
    """The marker object, or None when it is unparseable or malformed."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or any(key not in data for key in _HOLD_KEYS):
        return None
    head = data["head"]
    if not isinstance(head, str) or _FULL_SHA_RE.fullmatch(head) is None:
        return None
    if not isinstance(data["branch"], str) or not isinstance(data["gates"], list):
        return None
    return cast("dict[str, object]", data)


def _recorded_is_ancestor(repo: Path, recorded: str, target: str) -> bool | None:
    """Tri-state ancestry: True (ancestor or equal), False (provably not), None.

    A local copy of ``cw._git.is_ancestor`` with the third state, because this
    script must not import ``cw``. Runs through :func:`_bounded`, so a hung git
    is a timeout, which (like a launch failure or any exit other than 0/1) is
    ``None``: the caller then keeps the hold in force.
    """
    cmd = ["git", "-C", str(repo), "merge-base", "--is-ancestor", recorded, target]
    try:
        proc = _bounded(cmd, cwd=repo)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode == _ANCESTOR_RC:
        return True
    if proc.returncode == _NOT_ANCESTOR_RC:
        return False
    return None


def _classify_hold(
    repo: Path, record: dict[str, object], target: str | None
) -> HoldState:
    """Stale iff the branch provably differs or the ancestry check says exactly 1."""
    branch = _hold_git(repo, "branch", "--show-current") or None
    if branch is not None and branch != record["branch"]:
        return HoldState(HOLD_STALE, True, record)
    if target is None:
        return HoldState(HOLD_ACTIVE, False, record)
    ancestor = _recorded_is_ancestor(repo, str(record["head"]).lower(), target)
    if ancestor is False:
        return HoldState(HOLD_STALE, True, record)
    return HoldState(HOLD_ACTIVE, ancestor is True and branch is not None, record)


def _hold_state(repo: Path, target: str | None) -> HoldState:
    """Evaluate the hold on *repo* against the head *target* (None: unresolvable).

    ``none`` without a marker; ``corrupt`` for an unreadable or malformed
    marker or, inside a work tree, an unresolvable marker path; otherwise
    ``stale`` or ``active`` per :func:`_classify_hold`. Takes no lock: a torn
    read parses as corrupt, which is enforced.
    """
    path = _hold_marker_path(repo)
    if path is None:
        return _unresolvable_marker_state(repo)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return HoldState(HOLD_NONE, True)
    except OSError:
        return HoldState(HOLD_CORRUPT, False)
    record = _parse_hold_marker(text)
    if record is None:
        return HoldState(HOLD_CORRUPT, False)
    return _classify_hold(repo, record, target)


def _local_head(repo: Path) -> str | None:
    head = git("-C", str(repo), "rev-parse", "HEAD")
    return head or None


def _cwd_toplevel() -> Path | None:
    toplevel = git("rev-parse", "--show-toplevel")
    return Path(toplevel) if toplevel else None


def _enforced_hold(repo: Path | None, target: str | None) -> HoldState | None:
    """The hold's state when it is enforced for *target*, else None (also no repo)."""
    if repo is None:
        return None
    state = _hold_state(repo, target)
    return state if state.enforced else None


def _cwd_enforced_hold() -> HoldState | None:
    """The hold enforced for the cwd's repo and HEAD, for the verify downgrade."""
    repo = _cwd_toplevel()
    if repo is None:
        return None
    return _enforced_hold(repo, _local_head(repo))


def _sha8(sha: str | None) -> str:
    return sha[:8] if sha else HOLD_UNKNOWN_SHA8


def _hold_undo(repo: Path) -> str:
    return HOLD_UNDO_TEMPLATE.format(repo=repo)


def _hold_refusal(repo_path: Path | None) -> str | None:
    """The stderr text refusing to arm under an enforced hold, else None.

    *repo_path* is ``--repo-path`` (normalised to its toplevel), else the cwd's
    git toplevel; no repo at all means no hold. The target head is the repo's
    local HEAD.
    """
    if repo_path is not None:
        repo, _ = _normalize_repo_path(repo_path)
    else:
        repo = _cwd_toplevel()
    if repo is None:
        return None
    head = _local_head(repo)
    if _enforced_hold(repo, head) is None:
        return None
    return HOLD_WITHHELD_TEMPLATE.format(sha8=_sha8(head)) + _hold_undo(repo)


# --- no-arm marker: a person's run withholds auto-merge for one branch ---

NO_ARM_DIRNAME = "cw-no-arm"
NO_ARM_TEMPLATE = (
    "no-arm marker for branch {branch}: a person's guided run withheld auto-merge "
    "for this branch, so cw does not arm it. This is not a pr.auto_merge opt-out. "
    'To allow arming: "$FINALIZE" no-arm release --branch {branch}'
)


def _no_arm_dir(repo: Path) -> Path | None:
    """The marker directory, in the git dir every worktree of *repo* shares.

    ``None`` when git cannot resolve it.
    """
    out = _hold_git(repo, "rev-parse", "--git-common-dir")
    return repo / out / NO_ARM_DIRNAME if out else None


def _no_arm_file(directory: Path, branch: str) -> Path:
    """One flat file per branch: ``quote`` leaves no ``/`` and stays reversible."""
    return directory / quote(branch, safe="")


def _no_arm_marked(repo: Path, branch: str) -> bool:
    """Whether *branch* has a marker. A marker that cannot be ruled out counts."""
    directory = _no_arm_dir(repo)
    if directory is None:
        return _unresolvable_marker_state(repo).enforced
    try:
        _no_arm_file(directory, branch).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _any_no_arm_marker(repo: Path) -> bool:
    """Whether any branch may have a marker, so a PR's head has to be read."""
    directory = _no_arm_dir(repo)
    if directory is None:
        return _unresolvable_marker_state(repo).enforced
    try:
        return any(directory.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _no_arm_refusal(repo: Path) -> str | None:
    """The text refusing to arm *repo*'s checked-out branch, else None.

    A detached HEAD names no branch, so nothing is refused here; arm-automerge
    still decides by the PR's head branch.
    """
    branch = _hold_git(repo, "branch", "--show-current")
    if not branch or not _no_arm_marked(repo, branch):
        return None
    return NO_ARM_TEMPLATE.format(branch=branch)


def _verify_no_arm_text(pr_branch: str | None) -> str | None:
    """``verify``'s text when the PR's branch is marked in the cwd's repo."""
    repo = _cwd_toplevel()
    if repo is None or not pr_branch or not _no_arm_marked(repo, pr_branch):
        return None
    return NO_ARM_TEMPLATE.format(branch=pr_branch)


def _source_gate(source: merge_policy.ConfigSource) -> AutomergeGate:
    """The verdict of one config copy the branch cannot edit.

    Text that never mentions the key outside a comment contributes nothing, even
    when the YAML is broken, so a setup without the key is unaffected.
    """
    if source.state == merge_policy.ERROR:
        return _gate_refused(source.detail)
    if source.state != merge_policy.TEXT or not any(
        AUTOMERGE_KEY in line and not line.lstrip().startswith("#")
        for line in source.detail.splitlines()
    ):
        return _GATE_ALLOWED
    gate = _gate_from_text(source.detail, source.label)
    if gate.allowed or gate.reason is not None:
        return gate
    return replace(gate, source=source.label)


def _main_checkout_gate(repo: Path) -> AutomergeGate:
    return _source_gate(merge_policy.main_checkout_config(repo, _bounded))


def _base_ref_gate(repo: Path, base: str) -> AutomergeGate:
    return _source_gate(merge_policy.base_ref_config(repo, base, _bounded))


def _local_gate(repo: Path) -> AutomergeGate:
    """The worktree's own config, then the main checkout's; no ``gh`` call."""
    gate = read_automerge_gate(repo / PROJECT_CONFIG_PATH)
    if gate.allowed:
        return _main_checkout_gate(repo)
    return gate if gate.reason is not None else replace(gate, source=WORKTREE_SOURCE)


def _origin_error(repo: Path) -> str | None:
    """None when *repo* has an ``origin``; else ``""`` (no remote) or the git error."""
    present, error = merge_policy.has_origin(repo, _bounded)
    return None if present else error


def _open_pr_base(repo: Path) -> str:
    """The base of the OPEN PR for *repo*'s checked-out branch, or "" for no context."""
    try:
        view = _bounded(["gh", "pr", "view", "--json", "baseRefName,state"], cwd=repo)
        data = json.loads(view.stdout) if view.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return ""
    if not isinstance(data, dict) or data.get("state") != PR_STATE_OPEN:
        return ""
    base = data.get("baseRefName")
    return base if isinstance(base, str) else ""


def _base_for_pr(pr_number: int, repo: Path) -> tuple[str, str]:
    """:func:`_read_base_ref`, with a call that did not run folded into the reason."""
    try:
        return _read_base_ref(pr_number, repo)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return "", f"gh pr view --json baseRefName did not run: {exc}"


def _print_gate(gate: AutomergeGate, undeterminable: str) -> int:
    """Print true/false plus the refusal's source or reason; the check exit code."""
    print("true" if gate.allowed else "false")
    if gate.reason is not None:
        return _invocation_error(undeterminable.format(reason=gate.reason))
    if gate.allowed:
        return 0
    sys.stderr.write(DECLARED_FALSE_TEMPLATE.format(source=gate.source) + "\n")
    return 1


def _committed_gate(repo: Path, base: str | None) -> AutomergeGate:
    """The base-ref copy's verdict, for a repo whose ``origin`` was found.

    An empty or None *base* is no PR context: informational, never a refusal.
    """
    if not base:
        sys.stderr.write(NO_PR_CONTEXT_INFO + "\n")
        return _GATE_ALLOWED
    return _base_ref_gate(repo, base)


def cmd_check_merge_allowed(args: argparse.Namespace) -> int:
    """Print "true"/"false" for whether a direct ``gh pr merge`` is allowed.

    Reads only the copies a branch cannot edit: the main checkout's file and the
    one committed on the PR's base ref. ``--repo-path`` may be any checkout of the
    PR's repo; that checkout's own file is not read. Exit 0 + "true" allows; 1 +
    "false" is an explicit ``pr.auto_merge: false`` (source on stderr); 2 +
    "false" is a copy or a base that cannot be read. ``--no-pr`` reads the main
    checkout only.
    """
    repo, error = _normalize_repo_path(args.repo_path)
    if repo is None:
        return _invocation_error(error)
    gate = _main_checkout_gate(repo)
    if gate.allowed:
        gate = _merge_base_gate(repo, args.pr)
    return _print_gate(gate, MERGE_UNDETERMINABLE_TEMPLATE)


def _merge_base_gate(repo: Path, pr_number: int | None) -> AutomergeGate:
    """The base-ref verdict for ``check-merge-allowed`` (``None``: ``--no-pr``)."""
    origin_error = _origin_error(repo)
    if origin_error is not None:
        return _gate_refused(origin_error) if origin_error else _GATE_ALLOWED
    if pr_number is None:
        return _committed_gate(repo, None)
    base, reason = _base_for_pr(pr_number, repo)
    return _committed_gate(repo, base) if base else _gate_refused(reason)


def cmd_check_automerge_allowed(args: argparse.Namespace) -> int:
    """Print "true"/"false" for whether pr.auto_merge permits `gh pr merge --auto`.

    The seam ship-it.md and auto-dev-finalize.md shell out to before arming
    auto-merge, so .claude/project-config.yaml is read once, not
    independently by each (#2046); review-monitor.md and
    cw-session-watch/SKILL.md call arm-automerge directly, which consults
    the same seam. Exit 0 +
    "true" means arming is allowed; exit 1 + "false" means an explicit
    pr.auto_merge: false disallows it and the caller must skip the arm and
    leave the PR open. Exit 2 means an existing config's pr.auto_merge cannot
    be determined (prints "false", reason on stderr; fail closed, #2581) or
    --repo-path is not a directory or not inside a git work tree (prints
    nothing). A missing config file is still "true". A CI-evidence hold
    enforced for the repo's HEAD (#3618) also prints "false" and exits 1, with
    its own stderr text, and so does a no-arm marker on the checked-out branch;
    the pr.auto_merge refusals keep precedence.

    The main checkout's copy and the one committed on the open PR's base ref
    count too, so a branch can tighten the setting but not loosen it. The local
    copies and the hold are read before any ``gh`` call. With no open PR for the
    branch the base ref contributes nothing and stderr says so.
    """
    repo = _cwd_toplevel()
    if args.repo_path is not None:
        repo, error = _normalize_repo_path(args.repo_path)
        if repo is None:
            return _invocation_error(error)
    if repo is None:
        # Outside a repository: only the cwd-relative file can apply.
        gate = read_automerge_gate()
        if not gate.allowed and gate.reason is None:
            gate = replace(gate, source=WORKTREE_SOURCE)
        return _print_gate(gate, UNDETERMINABLE_TEMPLATE)
    gate = _local_gate(repo)
    if gate.allowed and (refusal := _hold_refusal(repo) or _no_arm_refusal(repo)):
        print("false")
        sys.stderr.write(refusal + "\n")
        return 1
    if gate.allowed:
        origin_error = _origin_error(repo)
        if origin_error is None:
            gate = _committed_gate(repo, _open_pr_base(repo))
        elif origin_error:
            gate = _gate_refused(origin_error)
    return _print_gate(gate, UNDETERMINABLE_TEMPLATE)


def _resolve_arm_repo_path(repo_path: Path | None) -> tuple[Path | None, str]:
    """The repo whose seam applies: --repo-path's toplevel, else the git toplevel.

    Returns ``(root, "")`` or ``(None, error)``. Never falls back to a
    cwd-relative or as-given path: gh acts on the repo it runs in, so the
    seam must be read from that same repo's root.
    """
    if repo_path is not None:
        return _normalize_repo_path(repo_path)
    toplevel = git("rev-parse", "--show-toplevel")
    if not toplevel:
        return None, "not in a git repository and --repo-path was not given"
    return Path(toplevel), ""


def _full_sha(value: str) -> str:
    """argparse type for --head-sha: a full 40-character hex SHA, lower-cased."""
    if _FULL_SHA_RE.fullmatch(value) is None:
        message = f"expected a full 40-character hex commit SHA, got {value!r}"
        raise argparse.ArgumentTypeError(message)
    return value.lower()


class MergeFreezeCheck(NamedTuple):
    """`check_merge_freeze`'s verdict: status, reason, and the base it read.

    ``reason`` is the refusal text (already the capped ``gh_stderr``) for
    ``refused``, why the check was not evaluated for ``skipped`` (``""`` for
    a silent skip: no script or no CHANGELOG.md), and ``""`` for ``ok``.
    """

    status: Literal["ok", "refused", "skipped"]
    reason: str
    base: str = ""


def _bounded(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run *cmd* in *cwd*, bounded by MERGE_FREEZE_TIMEOUT_SECONDS; raises on it."""
    return subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=MERGE_FREEZE_TIMEOUT_SECONDS,
        env=_git_env(),
    )


def _read_pr_ref(pr_number: int, repo_path: Path, name: str) -> tuple[str, str]:
    """``(<name>, "")`` or ``("", reason)`` from ``gh pr view --json <name>``."""
    view = _bounded(
        ["gh", "pr", "view", str(pr_number), "--json", name],
        cwd=repo_path,
    )
    if view.returncode != 0:
        reason = first_line(view.stderr, f"exited {view.returncode}")
        return "", f"gh pr view --json {name} failed: {reason}"
    try:
        data = json.loads(view.stdout)
    except json.JSONDecodeError as e:
        return "", f"could not parse gh pr view --json {name} output: {e}"
    value = data.get(name) if isinstance(data, dict) else None
    if not isinstance(value, str) or not value:
        return "", f"gh pr view carried no {name}"
    return value, ""


def _read_base_ref(pr_number: int, repo_path: Path) -> tuple[str, str]:
    """``(baseRefName, "")`` or ``("", reason)`` from ``gh pr view``."""
    return _read_pr_ref(pr_number, repo_path, "baseRefName")


def _refusal_text(stdout: str, base: str) -> str | None:
    """The capped ``gh_stderr`` for a definite violation; None if not one."""
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("ok") is not False:
        return None
    violations = data.get("violations")
    # Each row is withheld and redacted before the head cap below: a heading label
    # is raw CHANGELOG text, so a straddling secret must not reach the slice (#4043).
    rows = [
        _redact_secrets(_withhold_secret_lines(f"{v.get('tag')} ({v.get('detail')})"))
        for v in (violations if isinstance(violations, list) else [])
        if isinstance(v, dict)
    ]
    prefix = (
        f"{MERGE_FREEZE_PREFIX}: merging this PR into origin/{base} would change"
        f" released CHANGELOG section(s) "
    )
    details = ", ".join(rows) or "(unnamed)"
    suffix = (
        f". Run `cw worktree changelog-sync --base {base}` from this PR's worktree,"
        " push plainly, then arm again."
    )
    if len(prefix) + len(details) + len(suffix) <= GH_STDERR_LIMIT:
        return prefix + details + suffix
    available = max(0, GH_STDERR_LIMIT - len(prefix) - len(suffix))
    return prefix + details[:available] + suffix


def _read_mergeability(pr_number: int, repo_path: Path) -> tuple[str, str, str] | None:
    """Return ``(mergeable, mergeStateStatus, baseRefName)`` from ``gh pr view``.

    None on any failure. Fails open on purpose: the diagnosis is best-effort
    text, so an unreadable view leaves gh's own refusal text untouched.
    """
    try:
        view = _bounded(
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--json",
                "mergeable,mergeStateStatus,baseRefName",
            ],
            cwd=repo_path,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if view.returncode != 0:
        return None
    try:
        data = json.loads(view.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    mergeable = data.get("mergeable")
    state = data.get("mergeStateStatus")
    base = data.get("baseRefName")
    if not all(isinstance(v, str) for v in (mergeable, state, base)):
        return None
    return str(mergeable), str(state), str(base)


def _conflict_refusal_text(
    mergeable: str, state: str, base: str, gh_stderr: str
) -> str:
    """The hedged ``pr_conflicting:`` text, gh's own stderr kept, capped."""
    prefix = (
        f"{PR_CONFLICTING_PREFIX}: GitHub reports this PR as conflicting with"
        f" origin/{base} (mergeable={mergeable}, mergeStateStatus={state}); the"
        " conflict, not branch protection, is the likely cause of the refusal."
        " gh said: "
    )
    room = max(0, GH_STDERR_LIMIT - len(prefix))
    return prefix + gh_stderr[:room]


def _conflict_diagnosis(
    result: ArmResult, pr_number: int, repo_path: Path
) -> ArmResult:
    """Rewrite a failed arm's text when GitHub reports the PR conflicting (#3861).

    Text only: status, exit code, attempts and retry behaviour are unchanged.
    Runs only after gh actually refused (attempts made, non-zero exit) and
    never over a freeze refusal. A PR that is not CONFLICTING or DIRTY keeps
    gh's original text.
    """
    if result.status != ARM_STATUS_FAILED or result.attempts <= 0:
        return result
    if result.gh_exit_code in (None, 0):
        return result
    if result.gh_stderr.startswith(f"{MERGE_FREEZE_PREFIX}:"):
        return result
    read = _read_mergeability(pr_number, repo_path)
    if read is None:
        return result
    mergeable, state, base = read
    if mergeable not in _CONFLICT_STATES and state not in _CONFLICT_STATES:
        return result
    text = _conflict_refusal_text(mergeable, state, base, result.gh_stderr)
    result.gh_stderr = text
    result.detail = text
    return result


def _run_freeze_script(
    script: Path, repo_path: Path, base: str, head_sha: str
) -> MergeFreezeCheck:
    """Fetch origin/<base>, then run the freeze script's merged-result mode."""
    stage = _fetch_and_run_freeze_script(script, repo_path, base, head_sha)
    if isinstance(stage, MergeFreezeCheck):
        return stage
    return _classify_freeze_result(stage, base)


def _fetch_and_run_freeze_script(
    script: Path, repo_path: Path, base: str, head_sha: str
) -> subprocess.CompletedProcess[str] | MergeFreezeCheck:
    """Fetch the base and run the freeze script, returning a skip on failure."""
    refspec = f"+refs/heads/{base}:refs/remotes/origin/{base}"
    fetch_cmd = ["git", "fetch", "--no-tags", "origin", refspec]
    freeze_cmd = [
        sys.executable,
        str(script),
        "--merge-into",
        f"origin/{base}",
        "--head",
        head_sha,
        "--json",
        "--warn-on-error",
    ]
    stage = f"git fetch origin {base}"
    try:
        fetch = _bounded(fetch_cmd, cwd=repo_path)
        if fetch.returncode != 0:
            reason = first_line(fetch.stderr, "no output")
            return MergeFreezeCheck(
                "skipped",
                f"git fetch origin {base} exited {fetch.returncode}: {reason}",
                base,
            )
        stage = "the freeze script"
        return _bounded(freeze_cmd, cwd=repo_path)
    except subprocess.TimeoutExpired:
        reason = f"{stage} timed out after {MERGE_FREEZE_TIMEOUT_SECONDS:g}s"
        return MergeFreezeCheck("skipped", reason, base)
    except OSError as e:
        return MergeFreezeCheck("skipped", f"{stage} could not run: {e}", base)


def _classify_freeze_result(
    checked: subprocess.CompletedProcess[str], base: str
) -> MergeFreezeCheck:
    """Classify the freeze script's completed process."""
    if checked.returncode == _FREEZE_VIOLATION_RC:
        refusal = _refusal_text(checked.stdout, base)
        if refusal is not None:
            return MergeFreezeCheck("refused", refusal, base)
        return MergeFreezeCheck(
            "skipped", "freeze script exited 1 with unparseable output", base
        )
    if checked.returncode != 0:
        reason = first_line(checked.stderr, "no output")
        return MergeFreezeCheck(
            "skipped", f"freeze script exited {checked.returncode}: {reason}", base
        )
    if checked.stderr.strip():
        return MergeFreezeCheck("skipped", first_line(checked.stderr, ""), base)
    return MergeFreezeCheck("ok", "", base)


def check_merge_freeze(
    repo_path: Path, head_sha: str, *, pr_number: int
) -> MergeFreezeCheck:
    """Would merging *head_sha* into origin/<base> change a released section? (#3190)

    The arm-time layer of the release-cut CHANGELOG guard: GitHub's squash
    3-way merges the PR onto the current base, so a PR green before a release
    cut can still land its bullet inside the freshly released section. Order:
    no freeze script or no CHANGELOG.md under *repo_path* is a silent
    ``skipped`` before any gh call; then ``gh pr view --json baseRefName``, a
    bounded ``git fetch`` of the base, and the script's ``--merge-into
    origin/<base> --head <sha> --json --warn-on-error`` run. Every subprocess
    runs with ``cwd=repo_path``. Only exit 1 with a JSON ``ok: false`` is
    ``refused``; everything else fails open as ``ok`` or ``skipped`` (with a
    reason), and CI's merge-time step is the backstop.
    """
    script = repo_path / MERGE_FREEZE_SCRIPT
    if not script.is_file() or not (repo_path / MERGE_FREEZE_CHANGELOG).is_file():
        return MergeFreezeCheck("skipped", "")
    try:
        base, error = _read_base_ref(pr_number, repo_path)
    except subprocess.TimeoutExpired:
        return MergeFreezeCheck(
            "skipped",
            f"gh pr view --json baseRefName timed out after "
            f"{MERGE_FREEZE_TIMEOUT_SECONDS:g}s",
        )
    except OSError as exc:
        return MergeFreezeCheck(
            "skipped", f"gh pr view --json baseRefName could not run: {exc}"
        )
    if not base:
        return MergeFreezeCheck("skipped", error)
    return _run_freeze_script(script, repo_path, base, head_sha)


def _merge_freeze_refusal(
    args: argparse.Namespace, repo_path: Path
) -> ArmResult | None:
    """A refusal ArmResult on a definite violation, else None (warns on a skip)."""
    check = check_merge_freeze(repo_path, args.head_sha, pr_number=args.pr_number)
    if check.status == "skipped" and check.reason:
        sys.stderr.write(
            f"WARNING: {MERGE_FREEZE_PREFIX} not evaluated ({check.reason});"
            " arming without the merge-time check\n"
        )
    if check.status != "refused":
        return None
    return ArmResult(
        pr_number=args.pr_number,
        max_attempts=args.attempts,
        status=ARM_STATUS_FAILED,
        attempts=0,
        gh_stderr=check.reason,
        detail=(
            f"{MERGE_FREEZE_PREFIX}: arm refused before any gh pr merge call;"
            f" merging this PR into origin/{check.base} would change a released"
            " CHANGELOG section"
        ),
    )


def _ui_evidence_refusal(args: argparse.Namespace, repo_path: Path) -> ArmResult | None:
    """A refusal ArmResult when the UI-evidence gate holds the arm (#3940).

    ``ui_paths_regex`` comes from ``--require-ui-evidence``'s worktree (cw's own
    config copy), not ``--repo-path``; gh runs in ``repo_path`` as for the arm.
    Anything the gate cannot read refuses.
    """
    worktree: Path = args.require_ui_evidence
    root = _git_toplevel(worktree)
    if root is None:
        reason: str | None = ui_evidence.unreadable_reason(
            args.pr_number, f"{worktree} is not inside a git work tree"
        )
    else:
        reason = ui_evidence.hold_reason(
            args.pr_number,
            config_path=root / PROJECT_CONFIG_PATH,
            yaml_module=yaml,
            gh=lambda cmd: _bounded(cmd, cwd=repo_path),
        )
    if reason is None:
        return None
    prefix = reason.split(":", 1)[0]
    return ArmResult(
        pr_number=args.pr_number,
        max_attempts=args.attempts,
        status=ARM_STATUS_FAILED,
        attempts=0,
        gh_stderr=_cap_refusal(prefix, reason),
        detail=f"{prefix}: arm refused before any gh pr merge call",
    )


def _base_refusal_result(args: argparse.Namespace, prefix: str, text: str) -> ArmResult:
    """The zero-attempt refusal for a base guard hit (same shape as the UI gate)."""
    return ArmResult(
        pr_number=args.pr_number,
        max_attempts=args.attempts,
        status=ARM_STATUS_FAILED,
        attempts=0,
        gh_stderr=_cap_refusal(prefix, text),
        detail=f"{prefix}: arm refused before any gh pr merge call",
    )


def _base_unreadable_result(args: argparse.Namespace, reason: str) -> ArmResult:
    return _base_refusal_result(
        args,
        BASE_UNREADABLE_PREFIX,
        f"{BASE_UNREADABLE_PREFIX}: PR #{args.pr_number} base could not be read "
        f"({reason}); not arming auto-merge",
    )


def _base_refusal(args: argparse.Namespace, repo_path: Path) -> ArmResult | None:
    """A refusal ArmResult unless the live PR base equals ``--expect-base`` (#3985).

    Absent flag: no read, no refusal (existing callers are unchanged). Fails
    closed: a timeout, an OS error or an unreadable base refuses.
    """
    expected: str | None = getattr(args, "expect_base", None)
    if expected is None:
        return None
    number = args.pr_number
    base, reason = _base_for_pr(number, repo_path)
    if reason:
        return _base_unreadable_result(args, reason)
    if base != expected:
        return _base_refusal_result(
            args,
            BASE_MISMATCH_PREFIX,
            f"{BASE_MISMATCH_PREFIX}: PR #{number} targets base {base!r} but the "
            f"expected base is {expected!r}; not arming auto-merge. Retarget the "
            f"PR to {expected!r}, then requeue finalize",
        )
    return None


def _pre_arm_refusal(args: argparse.Namespace, repo_path: Path) -> ArmResult | None:
    """The guard `arm_automerge` runs once: the base check if asked, then the UI
    gate if asked, then the freeze. The base runs first, so a PR on the wrong
    base never reaches the freeze, which would evaluate against that base."""
    refusal = _base_refusal(args, repo_path)
    if refusal is not None:
        return refusal
    if args.require_ui_evidence is not None:
        refusal = _ui_evidence_refusal(args, repo_path)
        if refusal is not None:
            return refusal
    return _merge_freeze_refusal(args, repo_path)


def _hold_repo(args: argparse.Namespace) -> tuple[Path | None, int]:
    """The repo a ``ci-hold`` command acts on, or ``(None, exit_code)`` on error."""
    repo, error = _resolve_arm_repo_path(args.repo_path)
    if repo is None:
        return None, _invocation_error(error)
    return repo, 0


def _parse_hold_gates(raw: str) -> tuple[list[dict[str, object]] | None, str]:
    """``(gates, "")`` for a JSON array of ``{gate, checks}``, else ``(None, err)``."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "--gates-json is not valid JSON"
    if not isinstance(data, list):
        return None, "--gates-json must be a JSON array of {gate, checks} objects"
    for item in data:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("gate"), str)
            or not isinstance(item.get("checks"), list)
            or not all(isinstance(check, str) for check in item["checks"])
        ):
            return None, "--gates-json entries must be {gate: str, checks: [str]}"
    return cast("list[dict[str, object]]", data), ""


def _write_hold_marker(path: Path, record: dict[str, object]) -> str:
    """Atomically write the marker; ``""`` on success, else the failure cause."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return f"could not write {path}: {exc.strerror or type(exc).__name__}"
    return ""


def _remove_hold_marker(path: Path) -> str:
    """Remove the marker if present; ``""`` on success, else the failure cause."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        return f"could not remove {path}: {exc.strerror or type(exc).__name__}"
    return ""


def cmd_ci_hold_set(args: argparse.Namespace) -> int:
    """Record the hold at the current HEAD; an empty gate array clears it.

    Prints ``{"hold": "set", ...}`` or ``{"hold": "cleared"}`` and exits 0; exit
    2 on bad JSON, an unresolvable git path or HEAD, a detached HEAD (no branch
    to record) or a write failure (#3618).
    """
    repo, code = _hold_repo(args)
    if repo is None:
        return code
    gates, error = _parse_hold_gates(args.gates_json)
    if gates is None:
        return _invocation_error(error)
    path = _hold_marker_path(repo)
    if path is None:
        return _invocation_error(f"cannot resolve the {CI_HOLD_FILENAME} git path")
    if not gates:
        error = _remove_hold_marker(path)
        if error:
            return _invocation_error(error)
        print(json.dumps({"hold": "cleared"}, indent=2))
        return 0
    head = _local_head(repo)
    branch = _hold_git(repo, "branch", "--show-current")
    if head is None or _FULL_SHA_RE.fullmatch(head) is None:
        return _invocation_error("cannot resolve HEAD to record the hold")
    if not branch:
        return _invocation_error("detached HEAD: no branch to record the hold against")
    record: dict[str, object] = {
        "head": head,
        "branch": branch,
        "base": args.base,
        "gates": gates,
        "recorded": datetime.now(UTC).isoformat(),
    }
    error = _write_hold_marker(path, record)
    if error:
        return _invocation_error(error)
    print(
        json.dumps(
            {"hold": "set", "head": head, "gates": gates, "path": str(path)}, indent=2
        )
    )
    return 0


def cmd_ci_hold_status(args: argparse.Namespace) -> int:
    """Print the hold state as JSON (always JSON; ``--json`` is accepted).

    ``evaluated`` is False when the state was reached fail-closed. Exit 0;
    exit 2 only on an invocation error (#3618).
    """
    repo, code = _hold_repo(args)
    if repo is None:
        return code
    head = _local_head(repo)
    verdict = _hold_state(repo, head)
    record = verdict.record or {}
    payload = {
        "state": verdict.state,
        "evaluated": verdict.evaluated,
        "head": head,
        "recorded_head": record.get("head"),
        "gates": record.get("gates", []),
        "base": record.get("base"),
        "recorded": record.get("recorded"),
    }
    print(json.dumps(payload, indent=2))
    return 0


def cmd_ci_hold_release(args: argparse.Namespace) -> int:
    """Remove the hold (idempotent), reporting the state it was in.

    Exit 0; 1 when the marker exists but cannot be removed; 2 on an invocation
    error (#3618). The manual undo for a deliberate create-path wait.
    """
    repo, code = _hold_repo(args)
    if repo is None:
        return code
    was = _hold_state(repo, _local_head(repo)).state
    path = _hold_marker_path(repo)
    if path is None:
        sys.stderr.write(f"ERROR: cannot resolve the {CI_HOLD_FILENAME} git path\n")
        return 1
    error = _remove_hold_marker(path)
    if error:
        sys.stderr.write(f"ERROR: {error}\n")
        return 1
    print(json.dumps({"hold": "released", "was": was}, indent=2))
    return 0


def _no_arm_target(args: argparse.Namespace) -> tuple[Path, str] | int:
    """The ``(repo, branch)`` a ``no-arm`` command acts on, or its exit code."""
    repo, error = _resolve_arm_repo_path(args.repo_path)
    if repo is None:
        return _invocation_error(error)
    branch = args.branch or _hold_git(repo, "branch", "--show-current")
    if not branch:
        return _invocation_error("detached HEAD names no branch; pass --branch")
    return repo, branch


def _change_no_arm(repo: Path, branch: str, *, mark: bool) -> str:
    """Create or remove the marker; ``""`` on success, else the failure cause."""
    directory = _no_arm_dir(repo)
    if directory is None:
        return f"cannot resolve the {NO_ARM_DIRNAME} git path"
    marker = _no_arm_file(directory, branch)
    if not mark:
        return _remove_hold_marker(marker)
    try:
        directory.mkdir(exist_ok=True)
        marker.touch()
    except OSError as exc:
        return f"could not write {marker}: {exc.strerror or type(exc).__name__}"
    return ""


def cmd_no_arm(args: argparse.Namespace) -> int:
    """``no-arm set | status | release``: print ``{"branch", "marked"}``.

    ``set`` and ``release`` are idempotent. Exit 0; 1 when the marker cannot be
    changed; 2 on an invocation error, including a detached HEAD without
    ``--branch``.
    """
    target = _no_arm_target(args)
    if isinstance(target, int):
        return target
    repo, branch = target
    if args.no_arm_cmd != "status":
        error = _change_no_arm(repo, branch, mark=args.no_arm_cmd == "set")
        if error:
            sys.stderr.write(f"ERROR: {error}\n")
            return 1
    marked = _no_arm_marked(repo, branch)
    print(json.dumps({"branch": branch, "marked": marked}, indent=2))
    return 0


def _report_arm_failure(result: ArmResult) -> None:
    """Write the stderr line for a failed arm: a freeze refusal or gh's failure."""
    if result.gh_stderr.startswith(
        (
            f"{MERGE_FREEZE_PREFIX}:",
            f"{PR_CONFLICTING_PREFIX}:",
            f"{BASE_MISMATCH_PREFIX}:",
            f"{BASE_UNREADABLE_PREFIX}:",
            f"{HEAD_UNREADABLE_PREFIX}:",
            f"{ui_evidence.MISSING}:",
            f"{ui_evidence.UNREADABLE}:",
        )
    ):
        sys.stderr.write(f"ERROR: {result.gh_stderr}\n")
        return
    sys.stderr.write(
        f"ERROR: gh pr merge --auto failed after {result.attempts}/"
        f"{result.max_attempts} attempts (exit {result.gh_exit_code}): "
        f"{result.gh_stderr}\n"
    )


def _hold_skipped_result(args: argparse.Namespace, repo_path: Path) -> ArmResult | None:
    """A ``skipped`` ArmResult when a CI-evidence hold is enforced for --head-sha."""
    if _enforced_hold(repo_path, args.head_sha) is None:
        return None
    detail = HOLD_ARM_DETAIL_TEMPLATE.format(sha8=_sha8(args.head_sha))
    return ArmResult(
        pr_number=args.pr_number,
        max_attempts=args.attempts,
        status=ARM_STATUS_SKIPPED,
        detail=detail + _hold_undo(repo_path),
    )


def _head_for_pr(pr_number: int, repo_path: Path) -> tuple[str, str]:
    """The PR's head branch, or ``("", reason)`` on a timeout or OS error too."""
    try:
        return _read_pr_ref(pr_number, repo_path, "headRefName")
    except (subprocess.TimeoutExpired, OSError) as e:
        return "", f"gh pr view --json headRefName could not run: {type(e).__name__}"


def _no_arm_code(args: argparse.Namespace, repo_path: Path) -> int | None:
    """The arm's exit code when the PR's head branch is marked, else None.

    The PR decides, not *repo_path*'s checkout: review-monitor arms from the
    canonical checkout and a repair tree is detached. The head is read, with
    the arm's bounded retry, only while some marker exists; an unreadable head
    then refuses, because the PR may be the marked one.
    """
    if not _any_no_arm_marker(repo_path):
        return None
    head, reason = _with_arm_retry(
        args, lambda: _head_for_pr(args.pr_number, repo_path)
    )
    if not head:
        unreadable = _base_refusal_result(
            args,
            HEAD_UNREADABLE_PREFIX,
            f"{HEAD_UNREADABLE_PREFIX}: a no-arm marker exists and PR "
            f"#{args.pr_number}'s head branch could not be read ({reason}); not "
            "arming auto-merge",
        )
        print(json.dumps(unreadable.to_dict(), indent=2))
        _report_arm_failure(unreadable)
        return 1
    if not _no_arm_marked(repo_path, head):
        return None
    detail = NO_ARM_TEMPLATE.format(branch=head)
    sys.stderr.write(detail + "\n")
    return _skipped_for_config(args, detail)


def _skipped_for_config(args: argparse.Namespace, detail: str) -> int:
    """Report a deliberate refusal, named by *detail*, as a skipped arm (exit 3)."""
    skipped = ArmResult(
        pr_number=args.pr_number,
        max_attempts=args.attempts,
        status=ARM_STATUS_SKIPPED,
        detail=detail,
    )
    print(json.dumps(skipped.to_dict(), indent=2))
    return EXIT_ARM_DISALLOWED


def _config_refusal(args: argparse.Namespace, gate: AutomergeGate) -> int | None:
    """The arm's exit code when *gate* refuses, after reporting it; else None."""
    if gate.allowed:
        return None
    if gate.reason is not None:
        return _refuse_undeterminable(gate.reason)
    if gate.source == WORKTREE_SOURCE:
        return _skipped_for_config(args, WORKTREE_FALSE_DETAIL)
    detail = (
        DECLARED_FALSE_TEMPLATE.format(source=gate.source)
        + " -- no gh pr merge call was made"
    )
    sys.stderr.write(detail + "\n")
    return _skipped_for_config(args, detail)


def _with_arm_retry(
    args: argparse.Namespace, read: Callable[[], tuple[str, str]]
) -> tuple[str, str]:
    """*read*'s ``(value, "")`` or last ``("", reason)``, with the arm's own retry."""
    value, reason = "", ""
    for attempt in range(1, args.attempts + 1):
        value, reason = read()
        if value:
            break
        if attempt < args.attempts:
            time.sleep(args.backoff_seconds * attempt)
    return value, reason


def _arm_base(args: argparse.Namespace, repo_path: Path) -> tuple[str, str]:
    """The PR's base with the arm's own bounded retry: ``(base, "")`` or a reason."""
    return _with_arm_retry(args, lambda: _base_for_pr(args.pr_number, repo_path))


def _arm_base_ref_refusal(args: argparse.Namespace, repo_path: Path) -> int | None:
    """The arm's exit code when the PR's base ref refuses; None lets it proceed.

    No ``origin`` means there is no committed copy to read and no ``gh`` call.
    """
    origin_error = _origin_error(repo_path)
    if origin_error is not None:
        return _refuse_undeterminable(origin_error) if origin_error else None
    base, reason = _arm_base(args, repo_path)
    if base:
        return _config_refusal(args, _base_ref_gate(repo_path, base))
    unreadable = _base_unreadable_result(args, reason)
    print(json.dumps(unreadable.to_dict(), indent=2))
    _report_arm_failure(unreadable)
    return 1


def cmd_arm_automerge(args: argparse.Namespace) -> int:
    """Arm auto-merge on a PR with bounded retry and read-back (#2576).

    Re-checks the pr.auto_merge seam as `check-automerge-allowed` does. The
    worktree's and the main checkout's copies are read BEFORE any gh call: when
    either disallows arming this makes zero gh calls and exits 3 (#2046). The
    copy on the PR's base ref is read next, which takes one read-only `gh pr
    view`; a `false` there also exits 3 with no `gh pr merge` call. A base gh
    cannot name exits 1 with `pr_base_unreadable:` and `attempts: 0`.
    Prints one JSON result object on stdout; a persistent failure also writes
    gh's last stderr to stderr and exits 1.
    Before any gh pr merge call it runs the merge-time CHANGELOG freeze guard
    (`check_merge_freeze`, #3190), but only when the read-back shows the PR is
    neither armed nor MERGED (#3329): a definite violation also exits 1, with
    `status: failed`, `attempts: 0` and a `gh_stderr` beginning
    `changelog_merge_freeze:`; a guard that cannot evaluate warns on stderr
    and arms. With ``--require-ui-evidence`` the same guard first runs the
    UI-evidence gate (#3940): a PR that changes UI files with no screenshot or
    video in its description, or any input the gate cannot read, also exits 1
    with ``attempts: 0`` and a ``gh_stderr`` beginning ``ui_evidence_missing:``
    or ``ui_evidence_unreadable:``. After a persistent gh refusal, a PR whose
    read-back shows CONFLICTING or DIRTY gets a hedged `pr_conflicting:`
    gh_stderr (#3861); status, exit code and attempts are unchanged, and no
    pre-arm refusal is made.
    An existing config whose pr.auto_merge cannot be determined also makes
    zero gh calls and exits 2 with no JSON (fail closed, #2581). A CI-evidence
    hold enforced for --head-sha (#3618) likewise makes zero gh calls and
    exits 3 with ``status: skipped`` and its own ``detail``. While any no-arm
    marker exists, one read-only ``gh pr view`` names the PR's head branch: a
    marked one exits 3 the same way, an unreadable one exits 1 with
    ``pr_head_unreadable:`` and ``attempts: 0``.
    """
    if not shutil.which("gh"):
        return _invocation_error("`gh` CLI not found on PATH")
    if args.attempts < 1:
        return _invocation_error("--attempts must be >= 1")
    if args.backoff_seconds < 0:
        return _invocation_error("--backoff-seconds must be >= 0")
    repo_path, error = _resolve_arm_repo_path(args.repo_path)
    if repo_path is None:
        return _invocation_error(error)

    refused = _config_refusal(args, _local_gate(repo_path))
    if refused is not None:
        return refused

    held = _hold_skipped_result(args, repo_path)
    if held is not None:
        print(json.dumps(held.to_dict(), indent=2))
        sys.stderr.write(held.detail + "\n")
        return EXIT_ARM_DISALLOWED

    refused = _no_arm_code(args, repo_path)
    if refused is None:
        refused = _arm_base_ref_refusal(args, repo_path)
    if refused is not None:
        return refused

    result = arm_automerge(
        args.pr_number,
        head_sha=args.head_sha,
        attempts=args.attempts,
        backoff_seconds=args.backoff_seconds,
        cwd=repo_path,
        before_arm=lambda: _pre_arm_refusal(args, repo_path),
    )
    result = _conflict_diagnosis(result, args.pr_number, repo_path)
    print(json.dumps(result.to_dict(), indent=2))
    if result.status == ARM_STATUS_FAILED:
        _report_arm_failure(result)
        return 1
    return 0


@dataclass
class ReadyResult:
    """Structured result of a ``ready`` run (RFC 0016 R11, #2943)."""

    pr_number: int
    status: str = READY_STATUS_FAILED  # ready | already_ready | failed
    flipped: bool = False  # whether `gh pr ready` was called
    gh_exit_code: int | None = None
    gh_stderr: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _read_is_draft(
    pr_number: int, *, cwd: Path | None = None
) -> tuple[bool | None, str]:
    """Read ``isDraft`` back from gh in ``cwd``: ``(is_draft, error)``.

    ``is_draft`` is ``None`` (with ``error`` set) on any read failure.
    """
    result = run(["gh", "pr", "view", str(pr_number), "--json", "isDraft"], cwd=cwd)
    if result.returncode != 0:
        return None, result.stderr.strip() or f"gh pr view exited {result.returncode}"
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        return None, f"could not parse gh pr view output: {e}"
    if not isinstance(data, dict) or not isinstance(data.get("isDraft"), bool):
        return None, "gh pr view output carried no boolean isDraft"
    return bool(data["isDraft"]), ""


def mark_ready(pr_number: int, *, cwd: Path | None = None) -> ReadyResult:
    """Flip an adopted draft PR to ready for review, trusting the read-back.

    GitHub refuses auto-merge on a draft, so finalize runs this for an
    adopted row immediately before arming (RFC 0016 R11). An already-ready PR
    is a no-op success with no ``gh pr ready`` call. Otherwise ``gh pr
    ready`` runs and ``isDraft`` is read back: success only when it is now
    ``false``, whatever gh's exit code was.
    """
    result = ReadyResult(pr_number=pr_number)
    is_draft, error = _read_is_draft(pr_number, cwd=cwd)
    if is_draft is False:
        result.status = READY_STATUS_ALREADY
        result.detail = "isDraft read back false -- no gh pr ready call"
        return result
    if is_draft is None:
        result.gh_stderr = _cap_gh_stderr(error)
        result.detail = f"could not read isDraft before flipping: {error}"
        return result
    flip = run(["gh", "pr", "ready", str(pr_number)], cwd=cwd)
    result.flipped = True
    result.gh_exit_code = flip.returncode
    result.gh_stderr = _cap_gh_stderr(flip.stderr.strip())
    if flip.returncode != 0:
        result.detail = (
            f"gh pr ready exited {flip.returncode}; refusing to trust the read-back"
        )
        return result
    is_draft, error = _read_is_draft(pr_number, cwd=cwd)
    if is_draft is False:
        result.status = READY_STATUS_READY
        result.detail = "gh pr ready; isDraft read back false"
        return result
    result.detail = (
        f"gh pr ready exited {flip.returncode} but isDraft read back"
        f" {'true' if is_draft else 'unreadable: ' + error}"
    )
    return result


def cmd_ready(args: argparse.Namespace) -> int:
    """Mark an adopted draft PR ready for review (RFC 0016 R11, #2943).

    Prints one JSON result object. Exit 0 when ``isDraft`` reads back false
    (including an already-ready PR); exit 1 otherwise, with gh's stderr on
    stderr; exit 2 for an invocation error (no gh, bad --repo-path).
    """
    if not shutil.which("gh"):
        return _invocation_error("`gh` CLI not found on PATH")
    repo_path, error = _resolve_arm_repo_path(args.repo_path)
    if repo_path is None:
        return _invocation_error(error)
    result = mark_ready(args.pr_number, cwd=repo_path)
    print(json.dumps(result.to_dict(), indent=2))
    if result.status == READY_STATUS_FAILED:
        sys.stderr.write(
            f"ERROR: could not mark PR #{result.pr_number} ready: {result.detail}"
            f"{': ' + result.gh_stderr if result.gh_stderr else ''}\n"
        )
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prep_pr_finalize.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    verify = sub.add_parser("verify", help="Verify PR exists and emit ship summary")
    verify.add_argument("--branch", help="Branch to check (default: current branch)")
    verify.add_argument(
        "--base", default="main", help="Base branch for diff stats (default: main)"
    )
    verify.add_argument(
        "--require-automerge",
        action="store_true",
        help=(
            "Treat auto-merge-not-enabled as a required failure; an "
            "already-MERGED PR satisfies it "
            "(downgraded to optional when .claude/project-config.yaml "
            "sets pr.auto_merge: false)"
        ),
    )
    verify.add_argument(
        "--require-monitor",
        action="store_true",
        help=(
            "Treat monitor-not-registered as a required failure "
            "(downgraded to optional when .claude/project-config.yaml "
            "sets pr.auto_merge: false)"
        ),
    )
    verify.add_argument(
        "--json", action="store_true", help="Emit JSON instead of markdown"
    )
    verify.set_defaults(func=cmd_verify)

    check_allowed = sub.add_parser(
        "check-automerge-allowed",
        help=(
            "Print true/false for whether pr.auto_merge permits "
            "`gh pr merge --auto`: exit 0 allowed, exit 1 explicit "
            "pr.auto_merge: false in the worktree, the main checkout or the "
            "open PR's base ref, exit 2 undeterminable config or invalid "
            "--repo-path (fail closed)"
        ),
    )
    check_allowed.add_argument(
        "--repo-path",
        type=Path,
        help=(
            "Path inside the repository whose .claude/project-config.yaml "
            "should be read (normalized to the git toplevel; default: the git "
            "toplevel of the current directory)"
        ),
    )
    check_allowed.set_defaults(func=cmd_check_automerge_allowed)

    _add_check_merge_parser(sub)

    arm = sub.add_parser(
        "arm-automerge",
        help=(
            "Arm auto-merge on a PR, pinned to a verified head SHA, with "
            "bounded retry and read-back (#2576, #2581)"
        ),
    )
    arm.add_argument("pr_number", type=int, help="Pull request number to arm")
    arm.add_argument(
        "--attempts",
        type=int,
        default=ARM_MAX_ATTEMPTS,
        help=f"Max gh pr merge --auto calls (default: {ARM_MAX_ATTEMPTS})",
    )
    arm.add_argument(
        "--backoff-seconds",
        type=float,
        default=ARM_BACKOFF_SECONDS,
        help=(
            "Linear backoff base; sleeps backoff * n after the n-th failed "
            f"attempt (default: {ARM_BACKOFF_SECONDS})"
        ),
    )
    arm.add_argument(
        "--repo-path",
        type=Path,
        help=(
            "Path inside the repository (normalized to its git toplevel) whose "
            ".claude/project-config.yaml should be read (default: the git "
            "toplevel of the current directory)"
        ),
    )
    arm.add_argument(
        "--head-sha",
        required=True,
        type=_full_sha,
        help=(
            "Full 40-character SHA of the verified local HEAD. The arm is "
            "pinned to it with `gh pr merge --match-head-commit`, so it applies "
            "only if the PR head still matches at arm time (closes the "
            "verify-to-arm window); a mismatch fails the arm and gh's stderr "
            "is reported."
        ),
    )
    arm.add_argument(
        "--require-ui-evidence",
        type=Path,
        metavar="PR_WORKTREE",
        help=(
            "Refuse to arm a PR that changes UI files and has no screenshot or "
            "video in its description. PR_WORKTREE is a path inside the PR "
            "branch's worktree: ui_paths_regex is read from that worktree's "
            ".claude/project-config.yaml, whatever --repo-path says. Refuses "
            "when the config, file list or description cannot be read."
        ),
    )
    arm.add_argument(
        "--expect-base",
        metavar="BASE",
        help=(
            "Refuse to arm unless the PR's live baseRefName equals BASE, before "
            "any gh pr merge call (#3985). A mismatch or an unreadable base "
            "refuses with pr_base_mismatch: / pr_base_unreadable: on gh_stderr. "
            "Optional: callers that do not pass it read no base. Finalize's "
            "arm sites pass the row's base."
        ),
    )
    arm.set_defaults(func=cmd_arm_automerge)

    ready = sub.add_parser(
        "ready",
        help=(
            "Mark a draft PR ready for review and read back isDraft == false"
            " (an adopted draft PR, before arm-automerge; RFC 0016, #2943)"
        ),
    )
    ready.add_argument("pr_number", type=int, help="Pull request number to mark ready")
    ready.add_argument(
        "--repo-path",
        type=Path,
        help=(
            "Path inside the repository (normalized to its git toplevel) gh"
            " runs in (default: the git toplevel of the current directory)"
        ),
    )
    ready.set_defaults(func=cmd_ready)

    _add_ci_hold_parser(sub)
    _add_no_arm_parser(sub)

    return parser


def _add_check_merge_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register ``check-merge-allowed``, the check before a direct merge."""
    merge = sub.add_parser(
        "check-merge-allowed",
        help=(
            "Print true/false for whether a direct `gh pr merge` is allowed: "
            "exit 0 allowed, exit 1 explicit pr.auto_merge: false in the main "
            "checkout or on the PR's base ref, exit 2 unreadable (leave the PR "
            "for a human)"
        ),
    )
    merge.add_argument(
        "--repo-path",
        type=Path,
        required=True,
        help=(
            "Any checkout of the PR's repository. Its own project-config.yaml "
            "is not read"
        ),
    )
    context = merge.add_mutually_exclusive_group(required=True)
    context.add_argument("--pr", type=int, help="Pull request about to be merged")
    context.add_argument(
        "--no-pr",
        action="store_true",
        help="Setup verification before a PR exists: read the local copies only",
    )
    merge.set_defaults(func=cmd_check_merge_allowed)


def _add_ci_hold_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register ``ci-hold set|status|release`` (#3618)."""
    hold = sub.add_parser(
        "ci-hold",
        help=(
            "Per-worktree hold that stops arm-automerge and "
            "check-automerge-allowed from arming a PR whose mapped CI checks "
            "are not yet proven green (set | status | release)"
        ),
    )
    hold_sub = hold.add_subparsers(dest="hold_cmd", required=True)
    repo_help = (
        "Path inside the repository (normalized to its git toplevel) whose hold "
        "applies (default: the git toplevel of the current directory)"
    )

    hold_set = hold_sub.add_parser(
        "set",
        help=(
            "Record a hold for the current HEAD and the given deferred gates; "
            "an empty --gates-json array clears any hold"
        ),
    )
    hold_set.add_argument("--base", required=True, help="Base branch the PR targets")
    hold_set.add_argument(
        "--gates-json",
        required=True,
        help='JSON array of {"gate": <name>, "checks": [<check>, ...]} deferred to CI',
    )
    hold_set.add_argument("--repo-path", type=Path, help=repo_help)
    hold_set.set_defaults(func=cmd_ci_hold_set)

    hold_status = hold_sub.add_parser(
        "status",
        help="Print the hold state as JSON: none | active | stale | corrupt",
    )
    hold_status.add_argument(
        "--json", action="store_true", help="Accepted for symmetry; output is JSON"
    )
    hold_status.add_argument("--repo-path", type=Path, help=repo_help)
    hold_status.set_defaults(func=cmd_ci_hold_status)

    hold_release = hold_sub.add_parser("release", help="Remove the hold (idempotent)")
    hold_release.add_argument("--repo-path", type=Path, help=repo_help)
    hold_release.set_defaults(func=cmd_ci_hold_release)


def _add_no_arm_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register ``no-arm set|status|release``."""
    no_arm = sub.add_parser(
        "no-arm",
        help=(
            "Per-branch marker that withholds auto-merge for a run a person is "
            "guiding (set | status | release)"
        ),
    )
    no_arm_sub = no_arm.add_subparsers(dest="no_arm_cmd", required=True)
    for name, text in (
        ("set", "Withhold arming for the branch (idempotent)"),
        ("status", "Print whether the branch is marked, as JSON"),
        ("release", "Allow arming for the branch again (idempotent)"),
    ):
        command = no_arm_sub.add_parser(name, help=text)
        command.add_argument(
            "--repo-path",
            type=Path,
            help="Path inside the repository (default: the current directory's)",
        )
        command.add_argument(
            "--branch", help="Branch to act on (default: the one checked out)"
        )
        command.set_defaults(func=cmd_no_arm)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return cast("int", args.func(args))


if __name__ == "__main__":
    sys.exit(main())
