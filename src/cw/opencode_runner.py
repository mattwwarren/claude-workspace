"""OpenCode subprocess runner for OpencodeExecutor (#1669).

Parallel to local_runner.py's AiderRunner seam. OpencodeExecutor delegates
the ``opencode run --format json`` invocation to an OpencodeRunner so tests
can drive every disposition without spawning a real subprocess.

Fire-and-forget: like AiderRunner, launch() returns a live Popen and the
caller captures PID + start-time as a LocalLivenessHandle. The opencode run
completes asynchronously; reconcile/local harvest detects the dead process
and parses the JSONL log for the ``<<<AUTO_DEV_RESULT`` ... ``AUTO_DEV_RESULT>>>``
sentinel block.

opencode has no ``--output-schema`` (unlike codex); the result travels as
free-form text in ``text`` event payloads, harvested via the sentinel pattern
(#1669 R3, probe-confirmed).
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, Protocol, runtime_checkable

from cw.auto_dev_result import (
    BLOCKER_REASON_NO_RESULT_EMITTED,
    AutoDevResult,
    BlockedResult,
    Blocker,
    Health,
    Review,
    Scope,
    StageReached,
    parse_last_block_in_chunks,
)
from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.bindings_block import REVIEW_NO_TRACKER_LINE, render_bindings_block
from cw.executor_diagnostics import (
    append_diagnostics_pointer,
    build_executor_failure,
    persist_diagnostics_bundle,
)
from cw.executor_launch import _launch_logged_subprocess
from cw.models.bindings import Bindings, Harness
from cw.models.review_severity_bar import REVIEW_SEVERITY_BAR
from cw.opencode_clean_review import (
    CLEAN_REVIEW_SENTINEL_TEMPLATE,
    REVIEW_CONFIG_INSTRUCTION,
    clean_review_body,
)
from cw.worktree import apply_worker_tmpdir

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cw.executor_diagnostics import ExecutorFailureCategory
    from cw.models import TicketTask

_SCHEMA_VERSION: Literal[4] = 4

OPENCODE_LOG_RELATIVE_PATH: Path = Path(".cw", "opencode.log")
_OPENCODE_LOG_TAIL_CHARS = 4000  # matches local_runner's _AIDER_LOG_TAIL_CHARS

OPENCODE_NOT_FOUND = "opencode_not_found"
OPENCODE_NO_OUTPUT = "opencode_no_output"
UNEXPECTED_ERROR = "unexpected_error"
LIVENESS_UNAVAILABLE = "liveness_unavailable"

# The FINALIZE entry-point stage marker (mirrors STAGE3_REVIEW for codex).
# Used as the stage_reached for the stage-block on non-FINALIZE stages (#1670 R5).
STAGE4A_MERGE_GATE: StageReached = "stage4a_merge_gate"

_blocked_scope = Scope(
    tier="small",
    files=0,
    lines_estimate=0,
    lines_actual=0,
    forbidden_touched=False,
)
_FIXED_HEALTH = Health(
    lowest_agent_confidence="LOW",
    any_incomplete_risk=True,
    recommendation="EXIT_FOR_HUMAN_REVIEW",
)
_FIXED_REVIEW = Review(must_fix_initial=0, should_fix=0, fix_cycles_used=0)
_FIXED_NEXT_ACTIONS: list[str] = ["user_resolve_opencode_executor_failure"]

_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "HOME",
        "PATH",
        "TERM",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "SLACK_MCP_CLIENT_ID",
        "SLACK_MCP_CLIENT_SECRET",
    }
)


def opencode_available() -> bool:
    """Return True if the opencode binary is on PATH."""
    return shutil.which("opencode") is not None


@runtime_checkable
class OpencodeRunner(Protocol):
    """Testability seam for the opencode subprocess launch (#1669).

    Mirrors AiderRunner in local_runner.py — fire-and-forget: the caller does
    NOT wait, it captures the PID + start-time as a liveness handle and returns
    immediately. reconcile/local harvest later detects the dead process and
    parses the JSONL log for the sentinel.
    """

    def launch(
        self,
        worktree: Path,
        argv: list[str],
        env: dict[str, str],
    ) -> subprocess.Popen[bytes]:
        """Fire-and-forget spawn of the opencode process; return the live Popen."""
        ...


class RealOpencodeRunner:
    """Production implementation: launches opencode as a detached subprocess.

    Mirrors RealAiderRunner — redirects stdout to a per-worktree log file
    (``.cw/opencode.log``) for the harvest path to parse. Truncated ("w") on
    every call so a retry into the same worktree does not bleed a prior
    attempt's output into the next harvest read.
    """

    def launch(
        self,
        worktree: Path,
        argv: list[str],
        env: dict[str, str],
    ) -> subprocess.Popen[bytes]:
        return _launch_logged_subprocess(
            worktree, argv, env, OPENCODE_LOG_RELATIVE_PATH
        )


_HELP_PROBE_TIMEOUT_S = 10


@functools.lru_cache(maxsize=1)
def _supports_v1_flags() -> bool:
    """Return True if ``opencode run`` still advertises ``--pure`` and ``--dir``.

    opencode 2.x removed both flags (#2654); 1.x has them. Probed once per
    process from ``opencode run --help``. Any probe failure means "assume 2.x"
    (omit the flags), the form that is safe on both versions' argv parsers
    since the worker already runs with ``cwd=worktree``.
    """
    try:
        result = subprocess.run(
            ["opencode", "run", "--help"],
            capture_output=True,
            text=True,
            timeout=_HELP_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    help_text = result.stdout + result.stderr
    return "--pure" in help_text and "--dir" in help_text


def build_argv(
    model: str | None,
    worktree: Path,
    prompt: str,
    *,
    v1_flags: bool | None = None,
) -> list[str]:
    """Return the opencode argv for the given model, worktree, and prompt.

    Pins ``--format json`` (event stream for harvest) and ``--auto`` (auto-
    approve permissions not explicitly denied — essential for headless fire-
    and-forget operation where no TTY is available to answer prompts). The
    worktree is the process cwd (see ``_launch_logged_subprocess``). On
    opencode 1.x, ``--pure`` (no external plugins, #1669 R4) and ``--dir`` are
    also passed; opencode 2.x rejects both (#2654), so they are only emitted
    when ``v1_flags`` is true (default: probed via ``opencode run --help``).
    The prompt is the trailing positional, redacted in diagnostics by
    ``redact_argv``.
    """
    if v1_flags is None:
        v1_flags = _supports_v1_flags()
    argv: list[str] = ["opencode", "run", "--format", "json"]
    if v1_flags:
        argv.append("--pure")
    argv.append("--auto")
    if v1_flags:
        argv.extend(["--dir", str(worktree)])
    if model is not None:
        argv.extend(["--model", model])
    argv.append(prompt)
    return argv


def build_env(worktree: Path) -> dict[str, str]:
    """Return the subprocess env dict for opencode.

    Passes only an explicit allowlist of env vars. All operator shell secrets
    (AWS_*, tokens, etc.) are excluded by default. opencode reads its model
    config from its own config file (``~/.config/opencode/opencode.json``),
    not from env vars — no OPENAI_* overrides are needed (unlike aider's
    ``build_env``). MCP server auth env vars (SLACK_MCP_CLIENT_ID,
    SLACK_MCP_CLIENT_SECRET) are passed through because opencode's config
    references them via ``{env:...}`` substitution — without them, Slack MCP
    authentication silently fails in the subprocess. TMPDIR is required for
    tempfile access; it is no longer merely passed through from the parent
    but force-set (with TMP/TEMP) to *worktree*'s own scratch dir via
    :func:`cw.worktree.apply_worker_tmpdir` (#2470), so the worker never
    writes to the host's shared ``/tmp``.
    """
    env = {k: v for k, v in os.environ.items() if k in _ENV_ALLOWLIST}
    apply_worker_tmpdir(env, worktree)
    return env


# Entry-point stage_reached marker per supported pipeline stage. A failure
# sentinel MUST carry the marker of the stage the task was dispatched AT:
# dispatch maps stage_reached back to a pipeline Stage and walks task.stage
# FORWARD when the sentinel's stage is later than the task's
# (``_resolve_stage_walk``, src/cw/dispatch/routing/stage_walk.py), so a
# stage2_impl marker on a PLAN-stage failure silently advances the task past
# planning. Mirrors codex's STAGE3_REVIEW convention (codex_review/_const.py).
_STAGE_ENTRY_MARKERS: dict[str, StageReached] = {
    "plan": "stage1_plan",
    "impl": "stage2_impl",
    "review": "stage3_review",
    "finalize": STAGE4A_MERGE_GATE,
}

SUPPORTED_STAGES: frozenset[str] = frozenset(_STAGE_ENTRY_MARKERS)


def stage_entry_marker(stage_value: str) -> StageReached:
    """Return the entry-point ``stage_reached`` for a pipeline stage value.

    Unsupported stage values (e.g. ``harden``) fall back to
    ``STAGE4A_MERGE_GATE``, preserving the #1670 R5 stage-block convention.
    """
    return _STAGE_ENTRY_MARKERS.get(stage_value, STAGE4A_MERGE_GATE)


# The FINALIZE prompt points at the auto-dev-finalize.md command file. That
# flow was last judged backend-neutral at #1670 R6 (gh/git commands only); the
# doc has since gained Claude-only steps (the Skill tool for /prep-pr, Agent
# subagents), so opencode does not declare FINALIZE and the stage pre-flight
# (``cw.stage_preflight``, #3059, #3709) refuses it before spawn; this prompt is
# kept consistent with the doc for when the declaration grows. Resolution
# order: the worktree's own git-tracked copy first (per CLAUDE.md it is "the
# authoritative copy for anything a dispatched worker loads", and the global
# tree can silently drift), falling back to ``~/.claude/commands/`` for
# client-repo worktrees that carry no ``.claude/commands/`` of their own.
_FINALIZE_COMMAND_RELPATH = Path(".claude", "commands", "auto-dev-finalize.md")


def resolve_finalize_command_file(worktree: Path) -> Path:
    """Resolve the finalize command file: worktree copy first, home fallback."""
    worktree_copy = worktree / _FINALIZE_COMMAND_RELPATH
    if worktree_copy.is_file():
        return worktree_copy
    return Path.home() / _FINALIZE_COMMAND_RELPATH


# Shared prompt fragments. PLAN/IMPL/REVIEW prompts are self-contained: their
# auto-dev-{stage}.md command files orchestrate Claude Code-only machinery
# (Agent-tool subagent spawns, the Skill tool, $CW_SESSION, hook-written
# .claude/cw-context.json) that an opencode subprocess does not have, so
# pointing opencode at them stalls the run or invites an improvised,
# fabricated sentinel. Each prompt instead carries the stage's essential
# headless contract: the work, the durable artifacts, the honest failure
# exits, and the exact sentinel shape.


# #1418: the one shared-stash rule sentence. It rides the preamble, which the
# opencode prompts and the codex contract renders (contract_manifest._render)
# both reuse, so every runner without a PreToolUse hook still gets it. The
# stash stack is one reflog shared by every worktree, hence "pop" is unsafe.
GIT_STASH_RULE: Final = (
    "Never run `git stash`, `git stash pop` or `git stash clear`: the stash "
    "stack is shared by every worktree of the repository, so a pop can apply "
    "another session's work and an unrecovered stash silently loses yours. "
    "Set work aside with a temporary WIP commit instead."
)

# #3029: a `pgrep`/`pidof` wait loop matches every process on the host, so it
# can outlive the worker's own run. Rides the preamble like GIT_STASH_RULE.
PROCESS_WAIT_RULE: Final = (
    "Never wait in a `while` or `until` loop on `pgrep` or `pidof`: they match "
    "every process on the host, including other worktrees' identical test "
    "runs, and `pgrep -f` can also match your own shell, so the loop may never "
    "exit. Run the command in the foreground instead."
)

# #4062: `pkill`/`killall` match processes across the whole host, so they can
# kill another worktree's test run. Rides the preamble like PROCESS_WAIT_RULE.
HOST_KILL_RULE: Final = (
    "Never stop a process by name or pattern (`killall`, `pkill` other than "
    "`pkill -P <pid>` on a process you started, or `kill` fed by `pgrep` or "
    "`pidof`): these match processes across the whole host, so they can kill "
    "another worktree's test run. Signal the pid of what you started instead."
)


def _stage_preamble(stage_value: str, ticket_id: str) -> str:
    return (
        f"You are the auto-dev {stage_value.upper()} stage worker for ticket "
        f"{ticket_id}, running with --headless semantics: fire-and-forget, no "
        "TTY, no human available mid-run. Work only inside the current "
        "working directory (the session worktree); never run git mutations "
        "against any other checkout. "
        f"{GIT_STASH_RULE} "
        f"{PROCESS_WAIT_RULE} "
        f"{HOST_KILL_RULE} "
        "If a required input or tool is missing, "
        "stop and emit an honest blocked sentinel instead of improvising "
        "around it.\n\n"
    )


# cw-owned bookkeeping marker the opencode PLAN writes as the last line of its
# audit-copy comment and the IMPL prompt reads. It asserts nothing about plan
# review: ``plan-spec-reviewed`` stays claude-native, because an opencode PLAN
# runs no review stations and must not forge that sign-off.
PLAN_AUDIT_MARKER = "<!-- cw-opencode-plan"

_SENTINEL_FRAME = (
    "\nSentinel contract: your FINAL message must contain exactly one block "
    "of the form\n"
    "<<<AUTO_DEV_RESULT\n{...one JSON object...}\nAUTO_DEV_RESULT>>>\n"
    "Report only facts that are true — never claim a push, passing test, or "
    "review that did not happen. "
)


def _sentinel_rules(session_id: str | None) -> str:
    """Return the sentinel-contract fragment, keyed on whether a session id is known.

    ``session_id is None`` (a ``build_stage_prompt`` call that omits it):
    byte-identical to the pre-#2430 validate-only ``_SENTINEL_RULES`` string.

    ``session_id`` set: opencode pushes the result directly via
    ``cw result emit --session-id <session_id>`` (mirrors the detached Claude
    daemon's emit_cli primary path, #2382). A `field.path: message` validation
    failure is fixed and re-run; "Result already recorded" is treated as
    success. Any other non-zero exit records a
    ``cw_result_emit_fallback: <reason>`` friction entry and falls back to the
    validate-only path so a `cw` CLI outage never blocks the sentinel itself.
    """
    if session_id is None:
        return (
            _SENTINEL_FRAME
            + "If the `cw` CLI is on PATH, validate the JSON before emitting: "
            "printf '%s' \"$SENTINEL_JSON\" | cw result validate -\n"
        )
    return (
        _SENTINEL_FRAME
        + "Push the result directly: printf '%s' \"$SENTINEL_JSON\" | cw "
        f"result emit - --session-id {session_id}\n"
        'If it exits 0, or the output says "Result already recorded", you '
        "are done — frame the same JSON payload above unchanged regardless. "
        "If it exits non-zero with one or more `field.path: message` lines, "
        "fix each named field in $SENTINEL_JSON and re-run the same command "
        "until it exits 0 or reports already recorded. On any other "
        "non-zero exit (the `cw` CLI errors, times out, or is unreachable), "
        "append an entry `cw_result_emit_fallback: <first line of the "
        "error>` to $SENTINEL_JSON's friction_highlights, then fall back to "
        "printf '%s' \"$SENTINEL_JSON\" | cw result validate -\n"
    )


_PLAN_SENTINEL_TEMPLATE = """
Sentinel template (stage1_plan — branch/fork_point_sha are null, commits [],
pr null, and scope.lines_actual MUST be null at this stage):
<<<AUTO_DEV_RESULT
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "<stage_complete | plan_pending_approval | no_op | blocked>",
  "stage_reached": "stage1_plan",
  "scope": {"tier": "<small|large>", "files": 0, "lines_estimate": 0,
            "lines_actual": null, "forbidden_touched": false},
  "plan_source": "<github_issue_existing | generated | free_text | none>",
  "branch": null,
  "worktree_path": "<absolute worktree path>",
  "fork_point_sha": null,
  "commits": [],
  "pr": null,
  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
  "health": {"lowest_agent_confidence": "<HIGH|MEDIUM|LOW>",
             "any_incomplete_risk": false, "shortcuts": [],
             "recommendation": "<PROCEED|EXIT_FOR_HUMAN_REVIEW>",
             "downgrade_applied": false, "fix_loop_escalated": false},
  "friction_highlights": [],
  "ambiguities": [],
  "blocker": null,
  "prior_pr_warnings": [],
  "next_actions": []
}
AUTO_DEV_RESULT>>>
"""

_IMPL_SENTINEL_TEMPLATE = """
Sentinel template (stage2_impl — scope.lines_actual, scope.tier, and
health.lowest_agent_confidence are REQUIRED non-null at this stage):
<<<AUTO_DEV_RESULT
{
  "schema_version": 4,
  "ticket_id": "<ticket-id>",
  "status": "<stage_complete | blocked>",
  "stage_reached": "stage2_impl",
  "scope": {"tier": "<small|large>", "files": <changed files>,
            "lines_estimate": <plan estimate>,
            "lines_actual": <added+removed vs fork point>,
            "forbidden_touched": false},
  "plan_source": "<github_issue_existing | generated | free_text | none>",
  "branch": "<branch-name>",
  "worktree_path": "<absolute worktree path>",
  "fork_point_sha": "<fork point sha>",
  "commits": ["<pushed sha1>", "<pushed sha2>"],
  "pr": null,
  "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
  "health": {"lowest_agent_confidence": "<HIGH|MEDIUM|LOW>",
             "any_incomplete_risk": false, "shortcuts": [],
             "recommendation": "<PROCEED|EXIT_FOR_HUMAN_REVIEW>",
             "downgrade_applied": false, "fix_loop_escalated": false},
  "friction_highlights": [],
  "ambiguities": [],
  "blocker": null,
  "prior_pr_warnings": [],
  "next_actions": []
}
AUTO_DEV_RESULT>>>
"""

_REVIEW_SENTINEL_TEMPLATE = """
Sentinel template (stage3_review — scope.tier, scope.lines_actual, and
health.lowest_agent_confidence are REQUIRED non-null; review counts must be
the real ones, recorded before fixing):
<<<AUTO_DEV_RESULT
{
  "schema_version": 5,
  "ticket_id": "<ticket-id>",
  "status": "<stage_complete | review_pending_approval |
             empty_diff_blocked | blocked>",
  "stage_reached": "stage3_review",
  "scope": {"tier": "<small|large>", "files": <changed files>,
            "lines_estimate": 0,
            "lines_actual": <added+removed vs fork point>,
            "forbidden_touched": false},
  "plan_source": "<github_issue_existing | generated | free_text | none>",
  "branch": "<branch-name>",
  "worktree_path": "<absolute worktree path>",
  "fork_point_sha": "<fork point sha>",
  "commits": ["<pushed fix sha>"],
  "pr": null,
  "review": {"must_fix_initial": <initial count>,
             "should_fix": <initial count>,
             "fix_cycles_used": <cycles>, "deferred": 0, "agents_run": 1,
             "reviewed_sha": "<REVIEWED_SHA from step 4>"},
  "health": {"lowest_agent_confidence": "<HIGH|MEDIUM|LOW>",
             "any_incomplete_risk": false, "shortcuts": [],
             "recommendation": "<PROCEED|EXIT_FOR_HUMAN_REVIEW>",
             "downgrade_applied": false, "fix_loop_escalated": false},
  "friction_highlights": [],
  "ambiguities": [],
  "blocker": null,
  "prior_pr_warnings": [],
  "next_actions": []
}
AUTO_DEV_RESULT>>>
"""


def _plan_prompt(
    ticket_id: str, session_id: str | None = None, *, bindings_block: str
) -> str:
    return (
        _stage_preamble("plan", ticket_id)
        + bindings_block
        + "\nProduce the implementation plan for this ticket:\n"
        "1. Context: read .cw/context.json if present. Live-fetch the ticket "
        "body and ALL comments using the `tickets` binding in the bindings "
        "block above. If the ticket cannot be "
        f"fetched, emit blocked with blocker.reason "
        f'"{PLAN_MISSING_CONTEXT_BLOCKER_REASON}".\n'
        "2. If the ticket already contains a sufficient plan (file paths plus "
        "a phased approach), extract it verbatim instead of regenerating "
        '(plan_source "github_issue_existing").\n'
        "3. Pre-flight: read the files the ticket targets. If every requested "
        'change is already in the desired state, emit status "no_op" with '
        'next_actions ["close_issue_as_completed"] and health.recommendation '
        '"EXIT_FOR_HUMAN_REVIEW" — write no plan, create no branch.\n'
        "4. Otherwise write a test-first plan: Phase 1 = tests to write "
        "first, Phase 2 = implementation, with exact repo-relative file "
        "paths. Read CLAUDE.md and ARCHITECTURE.md first if present; read the "
        "real code you plan to touch — never guess field or function names. "
        "The plan MUST contain:\n"
        "   - a `## Files Modified` section listing EVERY file to be created "
        "or modified, one bullet per file in the exact form `- <repo-relative "
        "path> (~<N> lines)` — a downstream gate parses this section "
        "mechanically, tests included;\n"
        "   - exactly one scope line `**Scope tier:** <small|large> (<N> "
        "files, ~<M> lines, forbidden_touched=<true|false>)` — small means "
        "no touches to migrations or auth/security core, at any file or "
        "line count; large otherwise;\n"
        "   - a `## Ambiguities` section: exactly `NO_AMBIGUITIES`, or each "
        "interpretive choice with the assumption adopted and why it is safe. "
        "An ambiguity the ticket's sources of truth cannot settle → emit blocked with "
        'blocker.reason "plan_ambiguous" and the open question in '
        "blocker.details, rather than guessing.\n"
        "5. Write the full plan verbatim to .cw/plan.md in the worktree "
        "(the IMPL stage hard-requires this file), then post the same text "
        "as a ticket comment (the audit copy) with the tracker operations in "
        "step 1. The last line of the audit-copy comment must be exactly "
        f"`{PLAN_AUDIT_MARKER}: {ticket_id} -->` (a cw bookkeeping marker the "
        "IMPL stage uses to find this plan). Do not put that line in "
        ".cw/plan.md. This stage runs no review stations, so write no review "
        "sign-off marker of any kind.\n"
        "6. Exit status: scope small → stage_complete; scope large → "
        "plan_pending_approval (the orchestrator approves before implementation); "
        "already satisfied → no_op as above; anything unresolvable → blocked "
        "with a specific blocker.reason and details.\n"
        + _sentinel_rules(session_id)
        + _PLAN_SENTINEL_TEMPLATE
    )


def _impl_prompt(
    ticket_id: str, session_id: str | None = None, *, bindings_block: str
) -> str:
    return (
        _stage_preamble("impl", ticket_id)
        + bindings_block
        + "\nImplement the approved plan for this ticket:\n"
        "1. Read .cw/plan.md — the approved plan. If absent, fetch the newest "
        "ticket comment containing either marker: the ticket-specific marker "
        f"`{PLAN_AUDIT_MARKER}: {ticket_id} -->` (written by an opencode "
        "PLAN; it must be the comment's final line) or the claude-native "
        "`<!-- plan-spec-reviewed` marker (written by a claude-native PLAN; "
        "it may appear anywhere in the comment). Before honoring either marker, "
        "verify that "
        "the comment author is the authenticated pipeline identity: on GitHub "
        "resolve `ME=$(gh api user --jq .login)` and require "
        "`comment.author.login == ME`; on Linear resolve the pipeline identity "
        "through the MCP viewer/identity operation and require the comment "
        "author to match it. If identity resolution is empty or unavailable, "
        "or Linear exposes no viewer/identity operation, fail closed as "
        '"plan_missing" with blocker.details naming the identity failure and '
        "the Linear MCP tool surface when applicable; never trust marker text "
        "alone. Write its body to .cw/plan.md. Read and post comments with the "
        "`tickets` binding in the bindings block above. If no such comment "
        'exists, emit blocked with blocker.reason "plan_missing".\n'
        "2. Sync: `git fetch origin <default-branch>` and merge "
        "origin/<default-branch> into the current branch (a merge conflict "
        'here is blocked with blocker.reason "impl_failed"). Record '
        "FORK_POINT=$(git merge-base origin/<default-branch> HEAD) and use "
        "it for every diff below.\n"
        "3. Work test-first: write the plan's Phase 1 tests, watch them "
        "fail, implement Phase 2, watch them pass. Stay within the plan's "
        "`## Files Modified` enumeration — unplanned files are scope drift "
        "a downstream gate blocks on.\n"
        "4. Commit incrementally with conventional messages — never one "
        "end-of-run commit for a non-trivial change. The final commit MUST "
        "carry the trailer `Auto-Dev-Stage: impl-complete` "
        '(`git commit --trailer "Auto-Dev-Stage: impl-complete" ...`) — the '
        "pipeline's resume detector reads it.\n"
        "5. Run the repo's quality gates before declaring done (read "
        "CLAUDE.md for the exact list; for Python typically `ruff check`, "
        "`ruff format --check`, `mypy`, `pytest`). A gate still failing "
        "after 2 fix attempts → emit blocked with blocker.reason "
        '"impl_failed" and the verbatim failure output in blocker.details. '
        "Never suppress a failure with `# noqa` / `# type: ignore` / test "
        "skips to get green.\n"
        "6. Push with an explicit refspec: `git push -u origin "
        "HEAD:refs/heads/<branch-name>` (branch naming: dev/<ticket-slug> "
        "unless the plan names one), then verify `git rev-parse "
        "origin/<branch-name>` matches `git rev-parse HEAD`. Unpushed work "
        "is lost work — the next stage reads only origin.\n"
        "7. Exit status: stage_complete (never shipped — IMPL does not "
        "create a PR; pr stays null) with branch, fork_point_sha, the pushed "
        "commit SHAs, and scope.lines_actual = added+removed from "
        "`git diff --stat $FORK_POINT`; otherwise blocked as above.\n"
        + _sentinel_rules(session_id)
        + _IMPL_SENTINEL_TEMPLATE
    )


def _review_prompt(ticket_id: str, session_id: str | None = None) -> str:
    return (
        _stage_preamble("review", ticket_id)
        + REVIEW_CONFIG_INSTRUCTION
        + f"{REVIEW_NO_TRACKER_LINE}\n"
        + "Review the implementation branch for this ticket:\n"
        "1. Determine the default branch and record "
        "FORK_POINT=$(git merge-base origin/<default-branch> HEAD).\n"
        "2. Measure the diff first: if `git diff --numstat $FORK_POINT..HEAD` "
        "shows 0 files, emit status empty_diff_blocked with blocker.reason "
        '"empty_diff_no_commits" — a clean verdict over an empty branch '
        "reviewed nothing.\n"
        "3. Read .cw/plan.md if present. Review the ENTIRE diff "
        "adversarially: correctness, plan conformance, missing or weak "
        "tests, unhandled error paths, security. Run the repo's quality "
        "gates (read CLAUDE.md for the list). Classify each finding MUST_FIX "
        "or SHOULD_FIX and record the initial counts BEFORE fixing anything "
        "— those exact numbers go in the sentinel.\n"
        f"{REVIEW_SEVERITY_BAR}\n"
        "4. Fix every MUST_FIX (at most 2 fix cycles), re-running tests and "
        "gates after each cycle; commit and push fixes with `git push origin "
        "HEAD:refs/heads/<branch-name>`. MUST_FIX findings still unresolved "
        'after 2 cycles → emit blocked with blocker.reason "review_blocked" '
        "and the findings verbatim in blocker.details. After fixing (or "
        "confirming no MUST_FIX needed fixing), record "
        "REVIEWED_SHA=$(git rev-parse HEAD) — captured once, after any "
        "fix-cycle commits land and immediately before resolving scope tier "
        "and exit status below. Do not capture this earlier: a value captured "
        "before the fix loop would not reflect commits the fix loop pushes.\n"
        "5. Resolve scope.tier: the `**Scope tier:**` line in .cw/plan.md if "
        "present, else derive from the diff (small = no forbidden-area "
        "touches; large otherwise).\n"
        "6. Exit status: tier small with no unresolved MUST_FIX → "
        "stage_complete; tier large with no unresolved MUST_FIX → "
        "review_pending_approval (the orchestrator approves the ship). Set "
        "review.agents_run to 1 — you are the single reviewer; never report "
        "a review pass that did not happen. Set review.reviewed_sha to "
        "REVIEWED_SHA (step 4) — the post-fix-loop branch tip, or the "
        "unchanged HEAD when no fix cycle ran.\n"
        + _sentinel_rules(session_id)
        + _REVIEW_SENTINEL_TEMPLATE
    )


def _finalize_prompt(
    ticket_id: str, worktree: Path, session_id: str | None = None
) -> str:
    command_file = resolve_finalize_command_file(worktree)
    return (
        f"Run the auto-dev FINALIZE stage for ticket {ticket_id}. "
        f"Read and follow the instructions in {command_file} "
        f"(arguments: {ticket_id} --headless). "
        "The finalize flow runs: merge-gate check, PR creation, "
        "auto-merge enablement, read-back verification. "
        "When complete, set stage_reached to stage4a_merge_gate, "
        "stage4b_pr_create, or stage5_post_create as appropriate.\n"
        + _sentinel_rules(session_id)
    )


_TRACKER_STAGE_PROMPT_BUILDERS = {
    "plan": _plan_prompt,
    "impl": _impl_prompt,
}


def _clean_review_prompt(ticket_id: str, session_id: str | None = None) -> str:
    """The clean-mode REVIEW prompt (#2806); text lives in ``opencode_clean_review``."""
    return (
        _stage_preamble("review", ticket_id)
        + REVIEW_CONFIG_INSTRUCTION
        + clean_review_body(ticket_id)
        + _sentinel_rules(session_id)
        + CLEAN_REVIEW_SENTINEL_TEMPLATE
    )


def build_stage_prompt(
    stage_value: str,
    ticket_id: str,
    worktree: Path,
    session_id: str | None = None,
    *,
    clean_review: bool = False,
    bindings_block: str | None = None,
) -> str:
    """Build the opencode prompt for a supported auto-dev stage.

    FINALIZE points at the ``auto-dev-finalize.md`` command file, resolved
    worktree-first via ``resolve_finalize_command_file`` (#1670 R6 judged that
    flow backend-neutral; the stage pre-flight now refuses opencode FINALIZE
    before spawn, see ``cw.stage_preflight``, and this prompt is kept
    consistent with the doc for when the declaration grows). PLAN/IMPL/REVIEW get
    self-contained prompts carrying the stage's essential headless contract —
    their command files require Claude Code-only machinery an opencode
    subprocess cannot execute (see the shared-fragment note above). Raises
    ``KeyError`` for an unsupported stage value.

    ``session_id``, when known at spawn time, threads into every stage's
    sentinel rules (FINALIZE included, #3059) so the worker pushes its result
    via ``cw result emit --session-id`` instead of only validating it
    (#2430). FINALIZE's prompt still points at a command file for the flow
    itself; only its emit-then-frame text is the shared fragment.

    ``clean_review`` (the client's ``review.is_clean``, #2806) switches only
    the REVIEW stage to the converge-to-clean prompt, which drives the
    convergence ledger with ``cw review converge ... --loop-backend opencode``.
    It is ignored for every other stage, and ``False`` (the default) keeps the
    blocking REVIEW prompt byte-identical.

    ``bindings_block`` (#3703, RFC 0019 R2) is the rendered ``Bindings`` block
    that PLAN and IMPL read their tracker operations from (see
    ``cw.bindings_block``). ``None`` (the default) renders the unset block,
    whose wording tells the agent to block.
    """
    if stage_value == "finalize":
        return _finalize_prompt(ticket_id, worktree, session_id)
    if stage_value == "review":
        if clean_review:
            return _clean_review_prompt(ticket_id, session_id)
        return _review_prompt(ticket_id, session_id)
    if bindings_block is None:
        bindings_block = render_bindings_block(
            Bindings(), Harness.OPENCODE, ticket_id=ticket_id
        )
    return _TRACKER_STAGE_PROMPT_BUILDERS[stage_value](
        ticket_id, session_id, bindings_block=bindings_block
    )


def make_blocked(
    *,
    ticket_id: str,
    worktree: Path,
    reason: str,
    details: str = "",
    retry_eligible: bool | None = None,
    retry_delay_seconds: int | None = None,
    stage_reached: StageReached = "stage2_impl",
) -> AutoDevResult:
    """Return a typed blocked AutoDevResult for any OpencodeExecutor failure.

    Mirrors local_runner.make_blocked — opencode-specific ``next_actions`` only.

    Every production call site MUST pass ``stage_reached=stage_entry_marker(
    <stage value>)`` explicitly: the ``stage2_impl`` default exists only to
    mirror local_runner's signature (aider is IMPL-only, where it is always
    correct), and relying on it from a multi-stage caller mis-stages the
    failure — dispatch walks ``task.stage`` forward on a later-stage sentinel
    (see ``_STAGE_ENTRY_MARKERS``).
    """
    # §3.3 stage-coupled invariant (auto_dev_result/schema.py): a pre-impl
    # stage_reached requires scope.lines_actual to be null, post-impl requires
    # it non-null — so the fixed blocked scope must flip per marker.
    exited_pre_impl = stage_reached in ("stage1_plan", "stage1_pre_flight")
    scope = (
        _blocked_scope.model_copy(update={"lines_actual": None})
        if exited_pre_impl
        else _blocked_scope
    )
    return AutoDevResult(
        schema_version=_SCHEMA_VERSION,
        ticket_id=ticket_id,
        status="blocked",
        stage_reached=stage_reached,
        scope=scope,
        plan_source="none",
        review=_FIXED_REVIEW,
        health=_FIXED_HEALTH,
        blocker=Blocker(
            stage=stage_reached,
            reason=reason,
            details=details,
            retry_eligible=retry_eligible,
            retry_delay_seconds=retry_delay_seconds,
        ),
        next_actions=_FIXED_NEXT_ACTIONS,
        worktree_path=str(worktree),
    )


def _iter_text_events(log_content: str) -> Iterator[str]:
    """Yield the payload of each opencode ``text`` event, in log order.

    Lines that are blank, unparseable, not a JSON object, not a ``text`` event,
    or whose ``part.text`` is not a string are skipped.
    """
    for raw_line in log_content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") != "text":
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if isinstance(text, str):
            yield text


def extract_text_from_jsonl(log_content: str) -> str:
    """Parse opencode JSONL events and return concatenated text content.

    opencode's ``--format json`` stream emits events with a ``type`` field.
    Text content lives in ``text`` events:
    ``{"type": "text", "part": {"text": "..."}}``. The sentinel
    (opened by ``<<<AUTO_DEV_RESULT``, closed by ``AUTO_DEV_RESULT>>>``) is
    embedded in these text events. Returns the
    concatenation of all text event payloads, or empty string if no text events
    are found or the JSONL is unparseable.

    Sentinel selection must NOT run on this concatenation: a session's earlier
    text events can quote a prior stage's result, and joined with the final one
    they read as ``multiple_result_blocks``. Use :func:`parse_last_sentinel`.
    """
    return "".join(_iter_text_events(log_content))


def parse_last_sentinel(
    log_content: str, *, ticket_id: str
) -> AutoDevResult | BlockedResult | None:
    """Return the last real ``AUTO_DEV_RESULT`` for *ticket_id* in an opencode log.

    The log's ``text`` events (:func:`_iter_text_events`) are the chunk stream
    :func:`~cw.auto_dev_result.parse_last_block_in_chunks` selects over; that
    function owns the rules (the last COMPLETE frame wins, a block quoted for
    another ticket is ignored, a truncated or split final frame, the bare-fence
    fallback -- see its docstring, GitHub #2490). An empty *ticket_id* (a
    session with no associated ticket) disables the ticket-identity check.
    """
    return parse_last_block_in_chunks(
        _iter_text_events(log_content), ticket_id=ticket_id or None
    )


_UNUSABLE_SENTINEL_DETAILS_PREFIX = (
    "worker emitted an unusable AUTO_DEV_RESULT sentinel: "
)


def _unusable_sentinel_category(reason: str) -> ExecutorFailureCategory:
    """Diagnostics category for a parser-rejected sentinel, by its blocker reason."""
    return (
        "missing_output"
        if reason == BLOCKER_REASON_NO_RESULT_EMITTED
        else "schema_mismatch"
    )


def _persist_opencode_failure_diagnostics(
    *, session_id: str, log_tail: str, category: ExecutorFailureCategory
) -> None:
    """Write a diagnostics bundle of *category* for an opencode harvest failure.

    Mirrors local_runner._persist_aider_no_output_diagnostics. Never raises
    (persist swallows OSError).
    """
    failure = build_executor_failure(
        category=category,
        executor_name="opencode",
        session_id=session_id,
        argv=[],
        stdout_excerpt=log_tail,
        stderr_excerpt="",
    )
    persist_diagnostics_bundle(
        session_id=session_id,
        role_slug="opencode",
        failure=failure,
    )


def synthesize_opencode_result(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str | None = None,
) -> AutoDevResult:
    """Harvest the opencode JSONL log for a sentinel (#1669).

    Called by reconcile/local harvest AFTER the fire-and-forget opencode process
    has exited. Reads ``.cw/opencode.log``, parses the JSONL event stream,
    extracts text content, and feeds it to ``parse_stdout`` for sentinel
    extraction.

    - sentinel found in text → the parsed ``AutoDevResult`` of the LAST block in
      the log that is for ``task.ticket_id`` (:func:`parse_last_sentinel`,
      #2490); a block quoted for another ticket is never applied
    - a real block the parser rejects (``validation_failed``,
      ``no_result_emitted`` incl. a truncated frame, ``status_unknown``,
      ``schema_version_unsupported``) → blocked with the parser's reason and
      details, the details prefixed ``_UNUSABLE_SENTINEL_DETAILS_PREFIX`` (#2629)
    - no usable block / empty log / unparseable → ``OPENCODE_NO_OUTPUT`` (blocked,
      details from the log tail when readable)

    Every blocked result is retry-eligible and carries ``task.stage``'s own entry
    marker, so a PLAN-stage failure never reads as a later-stage
    self-escalation (see ``_STAGE_ENTRY_MARKERS``). The parser's own
    ``blocker.stage`` (always ``"unknown"``) is dropped.

    *session_id* is optional: when set, every blocked branch here also persists a
    diagnostics bundle (``missing_output`` or ``schema_mismatch``) and appends a
    ``[diagnostics: <path>]`` pointer.
    """
    log_path = worktree / OPENCODE_LOG_RELATIVE_PATH
    log_content = ""
    with contextlib.suppress(OSError):
        log_content = log_path.read_text(encoding="utf-8", errors="replace")
    log_tail = log_content[-_OPENCODE_LOG_TAIL_CHARS:] if log_content else ""

    if log_content:
        result = parse_last_sentinel(log_content, ticket_id=task.ticket_id)
        if isinstance(result, AutoDevResult):
            return result
        if isinstance(result, BlockedResult):
            return _blocked_with_diagnostics(
                task=task,
                worktree=worktree,
                session_id=session_id,
                log_tail=log_tail,
                reason=result.blocker.reason,
                details=(_UNUSABLE_SENTINEL_DETAILS_PREFIX + result.blocker.details)[
                    :_OPENCODE_LOG_TAIL_CHARS
                ],
                category=_unusable_sentinel_category(result.blocker.reason),
            )

    return _blocked_with_diagnostics(
        task=task,
        worktree=worktree,
        session_id=session_id,
        log_tail=log_tail,
        reason=OPENCODE_NO_OUTPUT,
        details=log_tail,
        category="missing_output",
    )


def _blocked_with_diagnostics(
    *,
    task: TicketTask,
    worktree: Path,
    session_id: str | None,
    log_tail: str,
    reason: str,
    details: str,
    category: ExecutorFailureCategory,
) -> AutoDevResult:
    """Build a retry-eligible blocked result, persisting diagnostics when possible.

    When *session_id* is set, the bundle holds the log tail and *details* gets the
    ``[diagnostics: <path>]`` pointer appended.
    """
    if session_id is not None:
        _persist_opencode_failure_diagnostics(
            session_id=session_id, log_tail=log_tail, category=category
        )
        details = append_diagnostics_pointer(details, session_id=session_id)
    return make_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=reason,
        details=details,
        retry_eligible=True,
        retry_delay_seconds=0,
        stage_reached=stage_entry_marker(task.stage.value),
    )
