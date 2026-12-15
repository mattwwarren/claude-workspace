"""Module-level constants and reason vocabulary for the codex-review package.

The coarse per-role ``ReviewerRunFailure.reason`` codes, the transient-failure
set that drives ``Blocker.retry_eligible``, the shared-deadline loop floor, and
the fine-grained :class:`ExecutorFailureCategory` -> reason mapping. Imported by
``_roles`` (failure classification) and ``_verdict`` (disposition).
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Protocol

from cw.auto_dev_result.schema._vocab import CODEX_MUST_FIX_FINDINGS

if TYPE_CHECKING:
    from cw.auto_dev_result import StageReached
    from cw.executor_diagnostics import ExecutorFailureCategory

STAGE3_REVIEW: StageReached = "stage3_review"
#: The codex PLAN executor's wire stage (#3060); ``make_codex_blocked`` keys the
#: plan ``next_actions`` label on it.
STAGE1_PLAN: StageReached = "stage1_plan"
#: The codex IMPL executor's wire stage (#3061); ``make_codex_blocked`` keys the
#: impl ``next_actions`` label on it.
STAGE2_IMPL: StageReached = "stage2_impl"
#: The codex FINALIZE executor's wire stages (#3062); ``make_codex_blocked``
#: keys the finalize ``next_actions`` label on all three. ``stage4a_merge_gate``
#: labels the gate parks and pre-PR faults, ``stage4b_pr_create`` a pre-PR
#: failure and ``stage5_post_create`` a failure once a PR exists.
STAGE4A_MERGE_GATE: StageReached = "stage4a_merge_gate"
STAGE4B_PR_CREATE: StageReached = "stage4b_pr_create"
STAGE5_POST_CREATE: StageReached = "stage5_post_create"

#: Step 4b comment title and artifact-header label for a codex-built result.
#: The Claude sibling is ``cw.claude_review.core.CLAUDE_REVIEWER_LABEL``.
CODEX_REVIEWER_LABEL = "Codex"

# Exit code Popen/RealCodexRunner reports when the codex binary is not on PATH
# (FileNotFoundError -> CodexRunResult(returncode=127, ...)); paired with a
# "command not found" stderr it classifies as a spawn_error (#1239). Lives here
# rather than in ``_roles`` because ``_capability`` needs it too and cannot
# import ``_roles`` (``_roles`` -> ``_context`` -> ``_capability`` would cycle).
_COMMAND_NOT_FOUND_RETURNCODE = 127

# The stderr text paired with that exit code. Shared by the claude runner that
# produces it and by ``_is_spawn_error`` that consumes it, so the marker is not
# kept in two places (#2791).
_COMMAND_NOT_FOUND_MARKER = "command not found"

# Matches a dotted major.minor.patch version number anywhere in a
# `codex --version` output line (#1238). Real CLI banners are name-prefixed
# (e.g. ``codex-cli 0.136.0``, confirmed live), not a bare version string —
# search the whole line rather than assuming the version is the first
# whitespace token. Shared by ``cw.executor``'s binary-presence probe and
# ``_capability``'s filesystem-capability probe (#1709) — both parse the same
# ``codex --version`` banner shape, so the pattern lives once, here.
_CODEX_VERSION_RE = re.compile(r"\d+(?:\.\d+){2}")

# Headless approval override (#1767, operator Decision 2026-11-09, option (a)).
# Every cw-launched ``codex exec`` carries ``-c approval_policy=never`` so an
# escalation request (a write the sandbox blocked, retried "with permission")
# is DENIED instead of answered by the host's approval setup.
#
# - ``codex exec`` (codex-cli 0.167.0) has no ``-a/--ask-for-approval`` flag
#   (``codex exec -a never ...`` fails ``error: unexpected argument '-a'
#   found``; only the top-level ``codex`` has it), so the override is the
#   config form, which ``exec`` accepts.
# - Why it is needed: a host ``~/.codex/config.toml`` with
#   ``approvals_reviewer = "auto_review"`` auto-approved escalated writes.
#   Live control, 2026-11-09, codex-cli 0.167.0: the model's blocked write was
#   retried as an elevated request and the file WAS created outside the
#   sandbox; the same prompt with this override exited 0, the file was NOT
#   created, and the model reported a read-only filesystem.
# - Scope: cw's headless launches only, as a per-argv ``-c``. It never reads or
#   edits the operator's ``~/.codex/config.toml``; an interactive ``codex``
#   keeps its own ``approvals_reviewer``. A hard-coded constant, deliberately
#   not a config knob: a knob to re-enable approvals would reopen the escape.
# - cw passes no ``--sandbox`` (#4253, RFC 0024 S2): the sandbox is whatever the
#   developer's codex configuration selects, a repository's
#   ``.codex/config.toml`` included. ``-c`` is a CLI-level setting, so this
#   override wins over any config layer.
_APPROVAL_POLICY_KEY_VALUE = "approval_policy=never"
_APPROVAL_POLICY_ARGV = ("-c", _APPROVAL_POLICY_KEY_VALUE)


def _exec_policy_argv() -> list[str]:
    """Return ``["-c", "approval_policy=never"]``, a fresh list each call.

    The one seam every ``codex exec`` argv builder (reviewer roles, fix
    cycles, capability probe, PLAN, IMPL, FINALIZE, tracker IO) emits its
    approval policy through. cw chooses no sandbox (#4253).
    """
    return list(_APPROVAL_POLICY_ARGV)


# The JSONL event stream and the no-rollout flags, emitted together by every
# argv that wants its usage read (#3063). One definition for the reviewer,
# PLAN, IMPL, FINALIZE and tracker-IO builders; the flag-rejection retries
# strip exactly this pair. The fix argv takes ``_JSON_FLAG`` alone: it keeps
# its rollouts, so no ``--ephemeral``.
_JSON_FLAG = "--json"
_EPHEMERAL_FLAG = "--ephemeral"
_AUDIT_ARGV_FLAGS = (_JSON_FLAG, _EPHEMERAL_FLAG)

# The lean reviewer profile (#1711), probed on codex-cli 0.167.0 only. Reviewer
# argvs append it right after the policy pair and before ``--json``. The
# developer's ``config.toml`` is loaded (#4253: cw no longer ignores user
# config); the ``-c`` overrides here still win over it. The retry strips only
# ``_AUDIT_ARGV_FLAGS``, so a codex that rejects a lean flag fails the role
# loudly. ``personality`` is left out: 0.167.0 lists it as removed.
# ``-c mcp_servers={}`` clears nothing by itself (codex-cli 0.177.1 leaves a
# configured server enabled), so the reviewer builder follows it with a
# ``-c mcp_servers.<name>.enabled=false`` per user- and system-layer server.
_STRICT_CONFIG_FLAG = "--strict-config"
_PROJECT_DOC_ARGV = ("-c", "project_doc_max_bytes=0")
_NO_MCP_ARGV = ("-c", "mcp_servers={}")
_LEAN_DISABLED_FEATURES = (
    "hooks",
    "memories",
    "multi_agent",
    "multi_agent_v2",
    "plugins",
    "plugin_sharing",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "computer_use",
)


def _lean_profile_argv() -> list[str]:
    """Return the lean profile block, a fresh list each call (#1711)."""
    argv = [
        _STRICT_CONFIG_FLAG,
        *_PROJECT_DOC_ARGV,
        *_NO_MCP_ARGV,
    ]
    for feature in _LEAN_DISABLED_FEATURES:
        argv += ["--disable", feature]
    return argv


class _SpawnProbeResult(Protocol):
    """The two fields of a runner result that identify a spawn failure.

    Satisfied by both ``CodexRunResult`` and ``ClaudeRunResult`` (#2791).
    """

    @property
    def returncode(self) -> int: ...

    @property
    def stderr(self) -> str: ...


def _is_spawn_error(result: _SpawnProbeResult) -> bool:
    """True when *result* is a runner failing to spawn at all (binary missing).

    Shared by ``_roles._classify_codex_failure`` (the fine-grained diagnostics
    taxonomy) and ``_capability._is_probe_error`` (#1709) — both need to
    recognize the same "codex binary not on PATH" signature, and a predicate
    kept in two places can silently drift as codex's failure signatures
    change. Does not check ``result.timed_out``: callers that also need to
    treat a timeout as "no answer" check that separately, since a spawn
    failure and a timeout are distinct outcomes worth telling apart upstream.
    """
    return (
        result.returncode == _COMMAND_NOT_FOUND_RETURNCODE
        and _COMMAND_NOT_FOUND_MARKER in result.stderr
    )


# Per-role failure reason codes (Resolution 4: reuse the existing coarse
# vocabulary per role rather than building a new typed taxonomy). These are
# owned here, not re-exported by executor.py — callers (including
# tests/test_codex_executor.py) import them directly from cw.codex_review.
CODEX_TIMEOUT = "codex_timeout"
CODEX_ERROR = "codex_error"
CODEX_REVIEW_UNPARSEABLE = "codex_review_unparseable"
# CODEX_MUST_FIX_FINDINGS is imported above from the one definition in
# cw.auto_dev_result.schema._vocab and re-exported by cw.codex_review.
__all__ = ["CODEX_MUST_FIX_FINDINGS"]
CODEX_BUDGET_EXHAUSTED = "budget_exhausted"
# The provider reported its model momentarily out of capacity ("Selected model
# is at capacity. Please try a different model.", codex exit 1 + a terminal
# turn.failed carrying that message) — #1836. Its own code rather than a
# reused sibling, for the same reason CODEX_MUST_FIX_MECHANICALLY_REJECTED is
# not CODEX_MUST_FIX_FINDINGS:
#
# - not CODEX_ERROR: that is the generic bucket for every *other* nonzero
#   exit, and it is deliberately non-transient (a real error reproduces on
#   retry). Leaving capacity blips there is exactly the #1836 bug — the ticket
#   parked instead of self-healing.
# - not CODEX_TIMEOUT: codex did not time out; it answered promptly, with a
#   refusal. Anything reading `reason` as "wall-clock timeout" (the
#   _run_codex_role warning, _format_failures_detail) would be misinformed.
# - not CODEX_BUDGET_EXHAUSTED: that reason is reserved for the shared-
#   deadline loop *skip* (run_codex_roles, which never reaches
#   _classify_codex_failure), so borrowing it would make a role that ran and
#   got a turn indistinguishable from one never attempted.
CODEX_MODEL_CAPACITY = "codex_model_capacity"
# The codex account hit its usage limit (#4171): codex exits non-zero with a
# terminal message containing "hit your usage limit", optionally naming the
# reset time. A reclassification of ``nonzero_exit`` like CODEX_MODEL_CAPACITY.
# It is transient (the limit resets) and a backend outage (nothing the prompt
# can change), and dispatch routes it to a same-stage requeue held behind the
# host-wide codex window (``cw.codex_limit_window``).
CODEX_USAGE_LIMIT = "codex_usage_limit"
# The backend refused the prompt for its size (#2864): codex exits non-zero
# with an ``input_too_large`` message naming ``actual_chars`` and
# ``max_chars``. A reclassification of ``nonzero_exit``, like
# CODEX_MODEL_CAPACITY, so it is not in _CATEGORY_TO_REASON. It is a
# content-level failure on a healthy backend, so it is deliberately NOT in
# BACKEND_DOWN_REASONS (``cw review confirm`` reports it as exit 4, not as an
# outage) and NOT in _TRANSIENT_FAILURE_REASONS (the same input fails the
# same way on every retry).
CODEX_INPUT_TOO_LARGE = "codex_input_too_large"
# The one rendering of a prompt-size rejection's two sizes (#2864): the
# producers (``_roles._input_too_large``, ``ReviewInputTooLargeError``) format
# it with :func:`format_input_sizes` and ``cw review confirm`` reads it back with
# INPUT_SIZES_PATTERN, so a wording change cannot desync them.
INPUT_SIZES_PATTERN = re.compile(r"actual_chars=(\d+) max_chars=(\d+)")


def format_input_sizes(actual: int | str, maximum: int | str) -> str:
    """The ``actual_chars=<n> max_chars=<m>`` text INPUT_SIZES_PATTERN parses."""
    return f"actual_chars={actual} max_chars={maximum}"


# The codex backend's prompt limit, in Python ``len(str)`` characters, taken
# from the observed rejection ``max_chars 1048576`` (#2864). ``cw review
# confirm`` passes it to ``run_review``, which shards a larger diff. A real
# limit lower than this fails loud as CODEX_INPUT_TOO_LARGE.
CODEX_MAX_PROMPT_CHARS = 1_048_576
# A partial review (some roles produced documents, but at least one selected
# role skipped or errored without one) blocks rather than silently shipping a
# reduced review pass — Decision 7 (#1236 finish spec).
CODEX_REVIEW_PARTIAL = "codex_review_partial"

# Standalone fix-loop park reason (#1464): a successful fix-cycle commit whose
# changed paths fall both outside the cycle-0 reviewed diff's file set AND
# match the sensitive-files registry. Deliberately NOT added to
# _CATEGORY_TO_REASON below — that dict maps ExecutorFailureCategory -> reason
# for codex-invocation failures, while this reason parks a
# successful-but-out-of-policy fix, a distinct axis.
CODEX_FIX_SCOPE_VIOLATION = "codex_fix_scope_violation"

# Fix-loop scope fence (#2485): a fix cycle changed a path outside the plan's
# ``## Files Modified`` manifest and the cycle-0 reviewed diff (which already
# carries any operator ``--scope-drift`` grant the IMPL session honored).
# Broader than CODEX_FIX_SCOPE_VIOLATION, which needs a sensitive-registry
# match too. Its own code rather than ``plan_scope_drift``: that reason is the
# IMPL gate's, and ``cw dev-queue approve --scope-drift`` refuses a row parked
# anywhere but IMPL, so reusing it would advertise a recovery verb that fails.
CODEX_FIX_SCOPE_DRIFT = "codex_fix_scope_drift"

# Fix-loop revert guard (#2492): a fix cycle restored most of the branch's
# changed files to their default-branch content (or emptied the branch diff
# outright) while addressing findings that name none of them — a fix that
# undoes the feature instead of patching it.
CODEX_FIX_REVERTED_BRANCH = "codex_fix_reverted_branch"

# Fix-loop guards (#2633). None of these belongs in _CATEGORY_TO_REASON (they
# park a cycle cw refused, not a failed codex invocation) or in
# _TRANSIENT_FAILURE_REASONS (a blind retry meets the same refusal).
#
# The worktree was not clean when a fix cycle was about to start (an
# unfinished merge, cherry-pick or revert, unmerged paths, or uncommitted
# changes), so the cycle's own edits could not be told apart from work already
# there. No fix invocation ran.
CODEX_FIX_DIRTY_START = "codex_fix_dirty_start"
# A fix cycle's ``git commit`` was rejected by a repo commit hook (pre-commit,
# commit-msg) after the one re-stage retry. Before #2633 this read as a bare
# ``codex_error`` with the hook output lost to the driver log.
CODEX_FIX_HOOK_FAILED = "codex_fix_hook_failed"
# A fix cycle's changes failed one of the repo's quality gates (#3056, the
# gates ``prep_pr_state.py detect-gates`` reports, pinned at cycle start) before
# the cycle was committed: a gate exited non-zero, dirtied the worktree, or the
# detector could not be run (missing or stale script). An operator park, not
# transient: a blind retry meets the same refusal. Not in _CATEGORY_TO_REASON.
CODEX_FIX_GATE_FAILED = "codex_fix_gate_failed"
# A fix cycle added code inside an allowed file beyond what the open findings
# justify: a new lock, on-disk state file or path constant, too many new
# top-level definitions, or more net source lines than the per-cycle or the
# loop-wide (#2648, cumulative since the fix loop began) budget.
CODEX_FIX_GROWTH_BUDGET = "codex_fix_growth_budget_exceeded"
# A fix cycle introduced something a binding operator constraint (the
# operator's ``auto-dev-preflight-resolutions`` comment) rules out.
CODEX_FIX_CONSTRAINT_VIOLATION = "codex_fix_constraint_violation"
CODEX_FIX_LOOP_GROWTH_GUARD_KEY = "codex_fix_loop_growth_guard_enabled"
CODEX_FIX_LOOP_CUMULATIVE_GROWTH_BUDGET_KEY = (
    "codex_fix_loop_cumulative_growth_budget_lines"
)

# Subject prefix of every fix-cycle commit (``<prefix> <N> — <summary>``).
# Shared so the empty-diff recovery hint (#2492) can pick fix-cycle commits out
# of a branch's log by the same literal the commit step writes.
FIX_CYCLE_COMMIT_PREFIX = "fix(review): codex fix cycle"


def is_fix_cycle_commit_subject(subject: str) -> bool:
    """Whether *subject* is the subject of a codex fix-cycle commit."""
    return subject.startswith(FIX_CYCLE_COMMIT_PREFIX)


# Review-exit guard park (#2354): the fix loop converged clean, but local HEAD
# is not on origin/<branch> and a self-heal push also failed. Reporting the
# clean result anyway would hand a later stage work that exists only locally.
CODEX_UNPUSHED_AT_EXIT = "codex_unpushed_at_exit"

# Clean-mode bookkeeping park (#2791): the codex review completed, but a ledger,
# git or file step of the converge-to-clean gate failed afterwards (an
# unreadable or foreign ledger, a merge-base failure, ``reviewed_sha != HEAD``,
# a failed save). Retry-eligible like CODEX_UNPUSHED_AT_EXIT, and the completed
# review and verdict are kept. Not in _CATEGORY_TO_REASON (no executor failure
# category maps here) and not transient (a foreign ledger repeats identically).
CODEX_CONVERGENCE_LEDGER_ERROR = "codex_convergence_ledger_error"

# Claude confirm-round park (#2791 G4): a ``claude -p`` reviewer role changed
# the worktree HEAD or ``git status`` (an operator hook, typically). Never
# retry-eligible: the operator inspects the worktree, which is left as found.
CODEX_REVIEW_WORKTREE_MUTATED = "codex_review_worktree_mutated"

# Fix-loop divergence guard (#2394): the fix loop grew the diff for a
# configured number of consecutive cycles (default 1 since #2633,
# ``codex_fix_loop_stall_cycles``) while making no net progress on the
# originally-found MUST_FIX findings: resolved originals minus new findings
# attributed to the loop's own code (#2665), so it also fires when resolved
# originals are offset by loop-attributed findings. Distinct from
# CODEX_MUST_FIX_FINDINGS (the cap was reached but findings may still be
# shrinking) and from REVIEW_TREADMILL_DETECTED (a single refused self-inflicted
# finding, not a loop-wide progress signal).
# Stops the loop BEFORE the cycle cap, unlike every other reason above.
FIX_LOOP_DIVERGING = "fix_loop_diverging"

# A review whose only MUST_FIX finding(s) were MECHANICALLY rejected — dropped
# by review_findings' validation (bad file/line anchor, evidence absent from
# the diff, ...) before any adjudication could weigh them on their merits
# (#1714). Sibling of CODEX_MUST_FIX_FINDINGS above, deliberately NOT the same
# reason: that one means "a real MUST_FIX survived validation and is open",
# this one means "something MUST_FIX-shaped was thrown away unread".
#
# The distinction is load-bearing for the fix loop. codex_fix_loop's entry gate
# reads ReviewVerdict.blocking, which stays False here by design — a finding
# rejected because its anchor could not be trusted must never be handed to a
# fix agent, which would ask codex to patch code the finding may not even
# describe. So this reason parks for an operator instead of autofixing.
# Same reason it is also NOT in _TRANSIENT_FAILURE_REASONS: retrying the
# identical review pass reproduces the identical rejection.
CODEX_MUST_FIX_MECHANICALLY_REJECTED = "codex_must_fix_mechanically_rejected"

# A reviewer whose whole document failed to parse while CLAIMING at least one
# MUST_FIX or SHOULD_FIX finding (#2029). The residual half of the sibling
# above: that one fires when a finding survived far enough to be recorded as a
# RejectedFinding an operator can read, this one when the document failed
# structurally and only a count of what was lost remains.
#
# Deliberately NOT CODEX_REVIEW_PARTIAL, which it is ordered ahead of: "the
# roster was incomplete" and "a role reported findings we then threw away
# unread" are different facts, and only the second says something was lost.
# Also NOT in _TRANSIENT_FAILURE_REASONS, for the same reason as the sibling
# above: re-running an identical review pass reproduces the identical
# schema mismatch, so retrying would park the ticket a second time instead of
# self-healing.
CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS = "codex_reviewer_failure_discarded_findings"

# next_actions label for codex_review's own blocked-result synthesis (#1835)
# — must NOT borrow blocked_result._FIXED_NEXT_ACTIONS
# ("user_resolve_local_executor_failure", a wire string kept for compatibility),
# which mislabels a Codex CLI subprocess failure as a local-executor failure.
# Kept prefixed
# user_resolve_ so it satisfies schema.USER_DIRECTED_PREFIXES and the
# blocked+terminal-reject next_actions invariant (see schema.py
# _check_next_actions_invariants).
_CODEX_REVIEW_BLOCKED_NEXT_ACTIONS: list[str] = ["user_resolve_codex_review_failure"]

# next_actions label for a codex PLAN blocked result (#3060): the REVIEW label
# above would tell the operator to resolve a review failure for a run that
# never reached review. ``make_codex_blocked`` selects it by ``stage_reached``.
_CODEX_PLAN_BLOCKED_NEXT_ACTIONS: list[str] = ["user_resolve_codex_plan_failure"]

# next_actions label for a codex IMPL blocked result (#3061), keyed the same way.
_CODEX_IMPL_BLOCKED_NEXT_ACTIONS: list[str] = ["user_resolve_codex_impl_failure"]

# next_actions label for a codex FINALIZE blocked result (#3062), keyed the
# same way on the three finalize stages.
_CODEX_FINALIZE_BLOCKED_NEXT_ACTIONS: list[str] = [
    "user_resolve_codex_finalize_failure"
]

# Backend-side failure reasons: the codex/claude backend itself errored or was
# at capacity, so nothing says it is up. A round whose every failed role is one
# of these is an outage (``cw review confirm`` exit 3, a ``confirm_backend_
# unavailable`` park), not a content failure (exit 4). The Claude round
# (``cw.claude_review.core``) and the codex path of ``cw review confirm`` both
# classify against this one set so the two cannot disagree.
BACKEND_DOWN_REASONS = frozenset({CODEX_ERROR, CODEX_MODEL_CAPACITY, CODEX_USAGE_LIMIT})

# Failure reasons transient enough that a retry might succeed without any
# code/config change on our side (the role either never got a turn at all,
# codex itself timed out, or codex reported that the provider was momentarily
# out of capacity, or the account hit its usage limit, #4171) — used to set
# Blocker.retry_eligible so reconcile can
# self-heal instead of parking the ticket (MUST_FIX 2; #1836 added the third).
_TRANSIENT_FAILURE_REASONS = frozenset(
    {CODEX_TIMEOUT, CODEX_BUDGET_EXHAUSTED, CODEX_MODEL_CAPACITY, CODEX_USAGE_LIMIT}
)

# Shared-deadline loop floor (Comment 3): never hand codex a per-role timeout
# below this; a role that cannot get at least this much budget is skipped as
# budget-exhausted instead.
_MIN_ROLE_TIMEOUT_SECONDS = 30

# Coarse per-fix-cycle wall-clock floor: a cycle needs at least one fix
# invocation plus one re-review role turn, so it must be able to afford two
# per-role floors. Shared by the fix-loop driver and confirm-feedback re-entry.
FIX_CYCLE_FLOOR_SECONDS = 2 * _MIN_ROLE_TIMEOUT_SECONDS

# Maps the fine-grained ExecutorFailureCategory (#1239 diagnostics taxonomy)
# to the coarse ReviewerRunFailure.reason vocabulary above — the single source
# of truth _run_codex_role delegates to instead of independently re-deriving
# the same reason via its own branch walk (#1330 item 5). Total (all 9
# category members are explicit keys, no .get() fallback) so a future category
# addition fails loudly (see test_category_to_reason_mapping_is_total) rather
# than silently KeyError-ing at runtime.
#
# spawn_error and nonzero_exit both map to CODEX_ERROR — exactly what the old
# `elif result.returncode != 0` branch produced for both shapes, so
# spawn_error's retry-eligibility (excluded from _TRANSIENT_FAILURE_REASONS)
# is unchanged by this refactor. runtime_error and semantic_validation_failure
# are unreachable through _classify_codex_failure today (the former was
# aider-only, and aider is removed; the latter is a reserved category with no
# live producer) — both
# get the closest semantically-adjacent reason purely so the dict is total.
_CATEGORY_TO_REASON: dict[ExecutorFailureCategory, str] = {
    "timeout": CODEX_TIMEOUT,
    "spawn_error": CODEX_ERROR,
    "nonzero_exit": CODEX_ERROR,
    "runtime_error": CODEX_ERROR,
    "missing_output": CODEX_REVIEW_UNPARSEABLE,
    "empty_output": CODEX_REVIEW_UNPARSEABLE,
    "invalid_json": CODEX_REVIEW_UNPARSEABLE,
    "schema_mismatch": CODEX_REVIEW_UNPARSEABLE,
    "semantic_validation_failure": CODEX_REVIEW_UNPARSEABLE,
}
