"""``cw review confirm`` -- the independent confirmation round (#2787, #2791).

Converge-to-clean review mode (``review.convergence: clean``) does not record a
clean ``confirm`` round on the loop's own say-so: an independent round must
also come back clean. This command runs that round, one full review pass with
no fix loop, over a dev-queue row's worktree and reports the outcome in an
exit-code contract the prose obeys (R19, R26, R29). ``--backend`` picks the
reviewer: ``codex`` (the default, for a Claude-native loop) or ``claude``
(``claude -p``, for a codex loop, #2791). The task lane's ``codex_review_per_role``
key picks one session per round, which reads the ticket and posts its own findings
(omitted or false, #4702), or one call per reviewer role. The contract is the same
for all of them:

- ``0``: the round ran to a verdict. NOT a clean signal by itself (R29):
  ``result_blocker_reason`` decides what the caller may record.
- ``3``: the backend is down and nothing else is. Causes ``binary_missing``,
  ``backend_error`` (a non-zero exit or error envelope from the backend
  itself, no document from any role) and ``crash`` (the review raised
  ``OSError``/``CwError``).
- ``4``: the round ran, or was attempted, on a healthy backend and failed on
  content. Causes ``plan_missing_context`` (a one-session round could not read
  the ticket), ``partial``, ``reviewers_failed``, ``worktree_mutated``,
  ``discarded_findings`` (a reviewer's document failed structurally while
  claiming MUST_FIX or SHOULD_FIX findings, so the findings are gone) and the
  prompt-size rejections ``input_too_large`` and ``file_too_large`` (the
  payload then also carries ``actual_chars`` and ``max_chars`` when known, and
  ``file`` for ``file_too_large``). A codex diff over the prompt limit is
  reviewed in per-directory shards first (#2864); these causes mean a prompt
  still did not fit.
- ``2``: a Click usage error, including an unknown ``--backend``.
- ``1``: a ``CwError`` (unknown ticket, unresolvable client, a convergence
  ledger diff base that cannot be verified or back-filled, #2800) or an
  uncaught exception: a cw or invocation fault, never reported as an outage.

The command imposes no deadline of its own on the review (ADR-0014): a slow
round is a queue-peek signal, never a kill and never an outage.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, NoReturn

import click

from cw.auto_dev_result.schema._vocab import PLAN_MISSING_CONTEXT_BLOCKER_REASON
from cw.cli._base import handle_errors
from cw.config import get_client
from cw.confirmation_jobs import validate_managed_round
from cw.dev_queue import load_dev_queue
from cw.dev_queue.crud import _find_ticket
from cw.exceptions import CwError
from cw.models import resolve_base_branch
from cw.models.orchestrator_config.stage import StageExecutorConfig
from cw.read_only_guard import READ_ONLY_ROLE_WROTE, TurnSnapshot, take_snapshot
from cw.review_convergence import (
    CONFIRM_CAUSE_BACKEND_ERROR,
    CONFIRM_CAUSE_BINARY_MISSING,
    CONFIRM_CAUSE_CRASH,
    LEDGER_RELATIVE_PATH,
    load_ledger,
    refresh_diff_base,
    save_ledger,
    unread_from_verdict,
    verify_diff_base,
)
from cw.ticket_snapshot import DEFAULT_SNAPSHOT_CONTEXT, context_for_client
from cw.tolerated_paths import tolerated_paths
from cw.worktree import resolve_task_worktree

from ._group import review

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_review import SessionRound
    from cw.confirmation_jobs import ConfirmationRun
    from cw.models import ClientConfig, TicketTask
    from cw.review_convergence import ResolutionSpec
    from cw.review_findings import CapturedDiff, ReviewVerdict
    from cw.ticket_snapshot import SnapshotContext
    from cw.ticket_snapshot._refresh import CourierFetch

#: Exit code of a confirm round whose backend is down (R19). A code of its own:
#: exit 1 is shared with ``handle_errors`` and Python's uncaught-exception exit.
CONFIRM_UNAVAILABLE_EXIT_CODE = 3
#: Exit code of a round that ran or was attempted on a healthy backend and
#: failed on content (R26, R29). Never recorded on the ledger.
CONFIRM_ROUND_FAILED_EXIT_CODE = 4

_CODEX = "codex"
_CLAUDE = "claude"
_BACKENDS = (_CODEX, _CLAUDE)
#: ``_format_failures_detail`` appends this pointer after the ``role (reason)``
#: pairs; the reasons are read from the text before it.
_DIAGNOSTICS_MARKER = " [diagnostics:"
_REASON_PATTERN = re.compile(r"\(([a-z_]+)\)")
_CALL_MUTATED_DETAIL = "the worktree HEAD or git status changed during the review call"


class RoundOutcome(NamedTuple):
    """One round's result and verdict.

    ``backend_down`` is the Claude round's own classification; ``None`` on the
    codex path, which reads it from the failure summary, except for a session
    whose process did not fail (``False``). ``session_round`` is set for a
    one-session round (#4702).
    """

    result: AutoDevResult
    verdict: ReviewVerdict | None
    backend_down: bool | None
    session_round: SessionRound | None = None


def _default_reasoning_effort() -> str | None:
    """The codex default effort ("high", #1711), or ``None`` if it is unpinned.

    ``StageExecutorConfig.reasoning_effort`` is ``ReasoningEffort | None``, so
    the ``.value`` read is narrowed explicitly. ``None`` leaves codex's own
    config in force. Read at call time, not import time.
    """
    default = StageExecutorConfig().reasoning_effort
    return default.value if default is not None else None


def _exit_with(payload: dict[str, object], code: int) -> NoReturn:
    """Print *payload* as JSON, then exit *code* (the ``check-voided`` shape)."""
    click.echo(json.dumps(payload, indent=2))
    raise click.exceptions.Exit(code)


def _unavailable(cause: str, detail: str, backend: str) -> NoReturn:
    """Exit 3: the backend is down. The only uncharged class."""
    _exit_with(
        {"available": False, "backend": backend, "cause": cause, "detail": detail},
        CONFIRM_UNAVAILABLE_EXIT_CODE,
    )


def _round_failed(
    cause: str,
    detail: str,
    backend: str,
    extra: dict[str, object] | None = None,
) -> NoReturn:
    """Exit 4: a content-level failure on a healthy backend.

    *extra* (#2864: a prompt-size rejection's sizes and file) is appended
    after the five fixed keys, so a payload without it is unchanged.
    """
    payload: dict[str, object] = {
        "available": True,
        "backend": backend,
        "round_failed": True,
        "cause": cause,
        "detail": detail,
    }
    payload.update(extra or {})
    _exit_with(payload, CONFIRM_ROUND_FAILED_EXIT_CODE)


def _confirmation_base(*, worktree: Path, ticket_id: str, base_branch: str) -> str:
    """The convergence ledger's pinned diff base, verified (#2800).

    The independent round must review the same change set as the loop, so it
    diffs from the ledger's ``diff_base`` (the merge-base with the default
    branch), never from ``fork_point``, which is the ledger's identity key and
    goes stale after a merge of the default branch. A pin that is not a
    commit, not an ancestor of HEAD, or no longer the live merge-base is a
    ``CwError`` (exit 1), never silently re-pinned.

    A ledger written before #2800 has no ``diff_base``. It is back-filled, not
    refused: :func:`refresh_diff_base` fetches the default branch and computes
    the live merge-base, which is recorded with one atomic ``save_ledger`` (the
    only ledger write this command makes) and returned. A base that cannot be
    computed, or a write that fails, is the same exit-1 ``CwError`` with
    nothing written. Without a ledger (a direct, non-convergence invocation)
    the configured branch is the base and nothing is written.
    """
    path = worktree / LEDGER_RELATIVE_PATH
    try:
        ledger = load_ledger(path)
    except (OSError, ValueError) as exc:
        msg = f"cannot read the convergence ledger at {path}: {exc}"
        raise CwError(msg) from exc
    if ledger is None:
        return base_branch
    if ledger.ticket_id != ticket_id:
        msg = (
            f"convergence ledger at {path} belongs to ticket "
            f"{ledger.ticket_id!r}, not {ticket_id!r}"
        )
        raise CwError(msg)
    if ledger.diff_base is not None:
        return verify_diff_base(worktree, ledger.diff_base, base_branch)
    diff_base = refresh_diff_base(worktree, base_branch)
    try:
        save_ledger(path, ledger.model_copy(update={"diff_base": diff_base}))
    except OSError as exc:
        msg = f"cannot record the diff base in the convergence ledger at {path}: {exc}"
        raise CwError(msg) from exc
    return diff_base


def _session_id(task: TicketTask) -> str:
    from cw.claude_review import CONFIRM_SESSION_ID_PREFIX

    return f"{CONFIRM_SESSION_ID_PREFIX}{task.session_id or task.ticket_id}"


@contextlib.contextmanager
def _diff_from_base(base_ref: str) -> Iterator[None]:
    """Capture the codex review diff from *base_ref* while the block runs.

    ``run_review`` uses its branch argument both for the review diff and for
    origin/<branch> scope measurement. Keep those concerns separate here:
    capture the confirmation diff from the convergence ledger's pinned diff
    base (#2800), while the review pipeline still receives the real client
    branch name for scope and diagnostics. The shared pipeline has no
    separate base-ref parameter yet, so this narrow command-boundary adapter
    supplies it, and puts back whatever the module held before.
    """
    from cw.codex_review._context import core as review_context
    from cw.codex_review._diff import _capture_diff

    capture_diff = _capture_diff
    previous = review_context.__dict__["_capture_diff"]

    def capture_from_base(
        capture_worktree: Path, _ignored_branch: str
    ) -> tuple[CapturedDiff, str, list[str]]:
        return capture_diff(capture_worktree, base_ref)

    review_context.__dict__["_capture_diff"] = capture_from_base
    try:
        yield
    finally:
        review_context.__dict__["_capture_diff"] = previous


def _run_round(
    *,
    task: TicketTask,
    worktree: Path,
    config_branch: str,
    base_branch: str,
    base_ref: str,
    model: str | None,
    reasoning_effort: str | None,
    resolution: ResolutionSpec | None = None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
    tolerated: frozenset[str] = frozenset(),
    recovery_refs: list[str] | None = None,
    session_round: SessionRound | None = None,
) -> RoundOutcome:
    """One codex review pass, no fix loop and no cw-imposed deadline (R20).

    ``cw.codex_review`` and ``RealCodexRunner`` are imported here, not at module
    scope: ``cw.cli.review`` is imported on every ``cw`` invocation, and a
    function-local name is the seam tests monkeypatch. The ``try`` wraps only
    ``run_review``: argument handling, the row and client lookups and the runner
    construction sit outside it, so none of them can be reported as an outage.

    ``run_review`` gets the codex prompt limit (#2864), read through the same
    deferred import at call time, so a diff over it is sharded. A prompt that
    still cannot fit raises ``ReviewInputTooLargeError`` before any codex
    call; that is a content-level exit 4, caught ahead of the outage clause.

    *resolution* (#2980) runs a conflict-resolution round over that spec
    instead: its diff is the spec's own, so the diff-base adapter is not
    installed. *tolerated* and *recovery_refs* reach each role's read-only
    guard (#4249). *session_round* (#4702) runs the pass as one session.
    """
    from cw.codex_review import (
        CODEX_MAX_PROMPT_CHARS,
        ReviewInputTooLargeError,
        run_review,
    )
    from cw.codex_runner import RealCodexRunner

    runner = RealCodexRunner()
    adapter = (
        _diff_from_base(base_ref) if resolution is None else contextlib.nullcontext()
    )
    try:
        with adapter:
            result, verdict = run_review(
                runner=runner,
                task=task,
                worktree=worktree,
                default_branch=config_branch,
                base_branch=base_branch,
                model=model,
                reasoning_effort=reasoning_effort,
                wall_clock_budget_seconds=None,
                session_id=_session_id(task),
                fix_loop_enabled=False,
                max_prompt_chars=CODEX_MAX_PROMPT_CHARS,
                resolution=resolution,
                snapshots=snapshots,
                tolerated=tolerated,
                recovery_refs=recovery_refs,
                session_round=session_round,
            )
    except ReviewInputTooLargeError as exc:
        _round_failed(exc.cause, str(exc), _CODEX, extra=exc.payload())
    except (OSError, CwError) as exc:
        _unavailable(CONFIRM_CAUSE_CRASH, f"{type(exc).__name__}: {exc}", _CODEX)
    # A session whose process did not fail had a healthy backend, whatever its
    # reviewer subagents reported.
    healthy = session_round is not None and not session_round.process_failures
    return RoundOutcome(result, verdict, False if healthy else None, session_round)


def _run_claude_round(
    *,
    task: TicketTask,
    worktree: Path,
    config_branch: str,
    base_branch: str,
    base_ref: str,
    model: str | None,
    resolution: ResolutionSpec | None = None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
    tolerated: frozenset[str] = frozenset(),
    recovery_refs: list[str] | None = None,
    session_round: SessionRound | None = None,
) -> RoundOutcome:
    """One Claude review pass (#2791), diffed from *base_ref*, no deadline.

    *tolerated* (#3693) reaches the per-role read-only guard; empty changes
    nothing. *recovery_refs* receives any ref the guard pins (#4249).

    Deferred imports for the same reason as :func:`_run_round`, and the same
    narrow ``try``: only ``run_claude_review`` itself can be a ``crash``.
    ``run_claude_review`` takes the diff base directly, so no capture adapter
    is needed, and it classifies ``backend_down`` per role itself.
    *resolution* (#2980) is forwarded: a conflict-resolution round over that
    spec. This path has no sharding, so such a prompt over the codex prompt
    limit raises ``ReviewInputTooLargeError`` before any call: a content-level
    exit 4 (``input_too_large``), caught ahead of the outage clause, nothing
    recorded.
    A plain confirm round passes no limit and is unchanged. *session_round* (#4702)
    runs the pass as one session.
    """
    from cw.claude_review import RealClaudeRunner, run_claude_review
    from cw.codex_review import CODEX_MAX_PROMPT_CHARS, ReviewInputTooLargeError

    runner = RealClaudeRunner()
    try:
        round_ = run_claude_review(
            runner=runner,
            task=task,
            worktree=worktree,
            default_branch=config_branch,
            base_branch=base_branch,
            base_ref=base_ref,
            model=model,
            wall_clock_budget_seconds=None,
            session_id=_session_id(task),
            resolution=resolution,
            max_prompt_chars=CODEX_MAX_PROMPT_CHARS if resolution is not None else None,
            snapshots=snapshots,
            tolerated=tolerated,
            recovery_refs=recovery_refs,
            session_round=session_round,
        )
    except ReviewInputTooLargeError as exc:
        _round_failed(exc.cause, str(exc), _CLAUDE, extra=exc.payload())
    except (OSError, CwError) as exc:
        _unavailable(CONFIRM_CAUSE_CRASH, f"{type(exc).__name__}: {exc}", _CLAUDE)
    return RoundOutcome(
        round_.result, round_.verdict, round_.backend_down, session_round
    )


def _failure_reasons(details: str) -> set[str]:
    """The per-role reasons in a ``role (reason); ...`` failure summary."""
    summary = details.split(_DIAGNOSTICS_MARKER, 1)[0]
    return set(_REASON_PATTERN.findall(summary))


def _fail_if_input_too_large(details: str, backend: str) -> None:
    """Exit 4 ``input_too_large`` when codex rejected a prompt for its size.

    A backend rejection naming the input size (#2864) is content-level: the
    backend is healthy and the same input fails the same way again, so it is
    never an outage. It wins over ``partial`` and ``reviewers_failed`` when any
    role reports it. The sizes come from the first ``actual_chars=<n>
    max_chars=<m>`` in *details* and are omitted when the rejection named
    none. Codex only; returns for any other summary.
    """
    from cw.codex_review import (
        CODEX_INPUT_TOO_LARGE,
        INPUT_SIZES_PATTERN,
        INPUT_TOO_LARGE_CAUSE,
    )

    if backend != _CODEX or CODEX_INPUT_TOO_LARGE not in _failure_reasons(details):
        return
    sizes = INPUT_SIZES_PATTERN.search(details)
    extra: dict[str, object] | None = (
        {"actual_chars": int(sizes.group(1)), "max_chars": int(sizes.group(2))}
        if sizes is not None
        else None
    )
    _round_failed(INPUT_TOO_LARGE_CAUSE, details, backend, extra=extra)


def _fail_without_verdict(
    details: str, *, backend: str, backend_down: bool | None
) -> NoReturn:
    """No reviewer produced a document: split backend-down from content failure.

    Every failed role a backend-side reason (a non-zero exit, a capacity
    ``turn.failed``, an error envelope) means nothing says the backend is up:
    exit 3. Any output that could not be parsed, or any other reason, means
    the backend ran: exit 4. The Claude round hands in its own per-role
    classification; the codex round's is read from the failure summary. A
    codex prompt-size rejection is checked first (#2864).
    """
    from cw.codex_review import BACKEND_DOWN_REASONS

    _fail_if_input_too_large(details, backend)
    if backend_down is None:
        reasons = _failure_reasons(details)
        backend_down = bool(reasons) and reasons <= BACKEND_DOWN_REASONS
    if backend_down:
        _unavailable(CONFIRM_CAUSE_BACKEND_ERROR, details, backend)
    _round_failed("reviewers_failed", details, backend)


def _discard_tally(severities: dict[str, int]) -> str:
    return ", ".join(
        f"{severity} x{count}" for severity, count in sorted(severities.items())
    )


def _discard_detail(verdict: ReviewVerdict) -> str:
    """The ``role (reason): <severity tally>`` pairs of the discarding failures."""
    return "; ".join(
        f"{failure.role} ({failure.reason}): "
        f"{_discard_tally(failure.discarded_finding_severities)}"
        for failure in verdict.run_failures_with_should_fix_discards
    )


def _fail_failed_round(
    reason: str | None, verdict: ReviewVerdict, details: str, backend: str
) -> None:
    """Exit 4 for the two verdict-carrying failures; return for every other verdict.

    A discarded-findings round is exit 4, never 0: an exit 0 would hand the
    caller a verdict that looks clean precisely because the lost findings are
    not in it (R29). ``codex_review_partial`` is reached only when no block
    reason applies, so a failed reviewer plus a MUST_FIX finding carries the
    MUST_FIX reason and stays exit 0. A partial round whose failures include
    a codex prompt-size rejection is ``input_too_large`` instead (#2864).
    """
    from cw.codex_review import (
        CODEX_REVIEW_PARTIAL,
        CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS,
    )

    if reason == CODEX_REVIEW_PARTIAL:
        _fail_if_input_too_large(details, backend)
        _round_failed("partial", details, backend)
    if reason == CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS:
        _round_failed("discarded_findings", _discard_detail(verdict), backend)


def resolve_round_inputs(
    *, ticket_id: str, client: str, worktree: Path, default_branch: str | None
) -> tuple[TicketTask, str]:
    """The row and the configured branch, after the worktree ownership checks.

    Every check here is a ``CwError`` (exit 1), never an outage.
    """
    client_config = get_client(client)
    task = _find_ticket(load_dev_queue(), ticket_id, client)
    expected_worktree = resolve_task_worktree(task, client_config)
    if expected_worktree is None:
        msg = f"Cannot resolve the worktree for ticket '{ticket_id}'"
        raise CwError(msg)
    if worktree.resolve() != expected_worktree.resolve():
        msg = (
            f"Worktree '{worktree}' does not belong to ticket '{ticket_id}'; "
            f"expected '{expected_worktree}'"
        )
        raise CwError(msg)
    # The flag is an explicit diff-base override; review config stays on the trust root.
    return task, default_branch or resolve_base_branch(client_config, task)


def _binary_present(backend: str) -> bool:
    if backend == _CLAUDE:
        from cw.claude_review import _which_claude

        return _which_claude() is not None
    return shutil.which(_CODEX) is not None


def require_backend_binary(backend: str) -> None:
    """Exit 3 ``binary_missing`` when *backend*'s executable is not on PATH."""
    if not _binary_present(backend):
        _unavailable(
            CONFIRM_CAUSE_BINARY_MISSING,
            f"{backend} executable not found on PATH",
            backend,
        )


def _courier_for(backend: str) -> CourierFetch | None:
    """The MCP refresh courier for a *backend* round (#3760).

    A codex round refreshes an MCP-bound ticket through one read-only codex
    turn. A claude round keeps ``no_binding`` on a non-GitHub tracker: it has
    no codex runner to run the turn on. The turn's usage is unrecorded here.
    Per-role and engine rounds only: a one-session round reads the ticket itself.
    """
    if backend == _CLAUDE:
        return None
    from cw.codex_runner import RealCodexRunner
    from cw.tracker_io import courier_refresher

    return courier_refresher(RealCodexRunner())


def _session_round_of(
    client_config: ClientConfig, task: TicketTask
) -> SessionRound | None:
    """The one-session round *task*'s lane asks for, or ``None`` (#4702)."""
    from cw.codex_background_session import session_round_for
    from cw.codex_plan._turn_io import TurnLog

    # Standalone confirmation invokes no repository skill.
    if client_config.review.engine is not None:
        return None
    return session_round_for(
        client_config,
        task,
        engine_configured=False,
        posts=TurnLog(),
    )


def _round_snapshots(
    client_config: ClientConfig,
    worktree: Path,
    backend: str,
    session_round: SessionRound | None,
) -> SnapshotContext:
    """How the round obtains the ticket snapshot; a session needs no courier."""
    from cw.codex_background_session import loop_snapshot_context

    snapshots = context_for_client(
        client_config,
        worktree,
        resolve_login=False,
        refresh=True,
        courier=_courier_for(backend) if session_round is None else None,
    )
    return loop_snapshot_context(snapshots, session_round)


def _store_posts(session_round: SessionRound, task: TicketTask) -> None:
    """Keep the ids the session reported on the ticket's rows (#4702).

    A failure to store them joins the round's own post failures, so the exit-0
    payload names it; the exit code does not change.
    """
    from cw.posted_comments import record_reported_comments

    posts = session_round.posts
    not_stored = record_reported_comments(
        task.ticket_id,
        task.client,
        {
            "posted_comment_ids": posts.ids,
            "post_failure_reason": "; ".join(posts.failures) or None,
        },
        session_id=_session_id(task),
    )
    if not_stored is not None:
        posts.add([], not_stored)


def run_backend_round(
    *,
    backend: str,
    task: TicketTask,
    worktree: Path,
    base_branch: str,
    base_ref: str,
    model: str | None,
    reasoning_effort: str | None,
    resolution: ResolutionSpec | None = None,
    snapshots: SnapshotContext | None = None,
    tolerated: frozenset[str] = frozenset(),
    recovery_refs: list[str] | None = None,
) -> RoundOutcome:
    """One review round on *backend*; exit 3/4 come from inside (#2980).

    *tolerated* (#3693) reaches each role's read-only guard on both backends
    (#4249), and the whole-call check. *recovery_refs* receives every ref a
    guard pins while restoring a role's write.

    The one place ``cw review confirm`` and ``cw review converge delta-confirm``
    launch a round, so a new round kwarg, a third backend or the effort default
    is changed here once. *reasoning_effort* is codex only; ``None`` is the
    codex default. *resolution* makes it a conflict-resolution round over that
    spec. *snapshots* (#3712) is how the pass obtains the ticket snapshot.

    The task's lane decides whether the round is one session (#4702). The comment
    ids a session reported are stored whatever the round's exit, a crash included:
    the comments were posted.
    """
    client_config = get_client(task.client)
    session_round = _session_round_of(client_config, task)
    # ``converge delta-confirm`` shares this helper and predates the snapshot
    # context kwarg. Resolve its omitted context here so resolution rounds
    # receive the same per-client refresh as regular confirm rounds.
    if snapshots is None:
        snapshots = _round_snapshots(client_config, worktree, backend, session_round)
    # stays on client.default_branch: review config is read from the trust root
    config_branch = client_config.default_branch
    try:
        if backend == _CLAUDE:
            return _run_claude_round(
                task=task,
                worktree=worktree,
                config_branch=config_branch,
                base_branch=base_branch,
                base_ref=base_ref,
                model=model,
                resolution=resolution,
                snapshots=snapshots,
                tolerated=tolerated,
                recovery_refs=recovery_refs,
                session_round=session_round,
            )
        return _run_round(
            task=task,
            worktree=worktree,
            config_branch=config_branch,
            base_branch=base_branch,
            base_ref=base_ref,
            model=model,
            reasoning_effort=(
                reasoning_effort
                if reasoning_effort is not None
                else _default_reasoning_effort()
            ),
            resolution=resolution,
            snapshots=snapshots,
            tolerated=tolerated,
            recovery_refs=recovery_refs,
            session_round=session_round,
        )
    finally:
        if session_round is not None:
            _store_posts(session_round, task)


def _fail_unread_ticket(outcome: RoundOutcome, backend: str) -> None:
    """Exit 4 ``plan_missing_context`` when the session could not read the ticket.

    It outranks a verdict: reviewers that never saw the ticket judged the diff
    without its requirements (#4702).
    """
    from cw.codex_review import confirm_ticket_detail

    blocker, session_round = outcome.result.blocker, outcome.session_round
    if blocker is not None and blocker.reason == PLAN_MISSING_CONTEXT_BLOCKER_REASON:
        detail = blocker.details
    elif session_round is not None and session_round.ticket_errors:
        detail = session_round.ticket_errors[0]
    else:
        return
    _round_failed(
        PLAN_MISSING_CONTEXT_BLOCKER_REASON, confirm_ticket_detail(detail), backend
    )


def posted_fields(outcome: RoundOutcome) -> dict[str, object]:
    """The two post keys of a one-session round's payload, else nothing (#4702)."""
    if outcome.session_round is None:
        return {}
    stamped = outcome.session_round.posts.stamp(outcome.result)
    return {
        "posted_comment_ids": stamped.posted_comment_ids,
        "post_failure_reason": stamped.post_failure_reason,
    }


def _refs_extra(recovery_refs: list[str]) -> dict[str, object] | None:
    """The exit-4 ``recovery_refs`` key, only when a guard pinned a ref (#4249)."""
    return {"recovery_refs": list(recovery_refs)} if recovery_refs else None


def _artifacts_beside_ledger(snapshot: TurnSnapshot) -> list[tuple[str, str]]:
    """The hashed artifacts, less the ledger.

    A concurrent ledger write is reported by the ledger's own digest check, as a
    refused record rather than a mutated worktree.
    """
    ledger = LEDGER_RELATIVE_PATH.as_posix()
    return [entry for entry in snapshot.artifacts if entry[0] != ledger]


def verified_verdict(
    *,
    backend: str,
    worktree: Path,
    before: TurnSnapshot,
    outcome: RoundOutcome,
    tolerated: frozenset[str],
    recovery_refs: list[str],
) -> tuple[ReviewVerdict, str | None]:
    """The round's verdict and blocker reason, or exit 4 / exit 3 (#2980).

    The one failure mapping ``cw review confirm`` and ``cw review converge
    delta-confirm`` share. A worktree that changed across the whole call
    (either backend, compare only), or a round whose read-only guard refused a
    role (G4, #4249: ``codex_review_worktree_mutated`` or
    ``read_only_role_wrote``), is ``worktree_mutated``; the refs the guards
    pinned ride in ``recovery_refs`` when there are any. Once a role guard has
    restored the tree the whole-call compare sees nothing, so the reason check
    is what keeps the wire value. A session that could not read the ticket is
    ``plan_missing_context`` (#4702). No verdict is exit 3 when every failed role
    failed on the backend side, else exit 4; a partial or a
    discarded-findings round is exit 4. Returns only a verdict the caller may
    act on, with the ``result_blocker_reason`` that decides what it means.
    """
    from cw.codex_review import CODEX_REVIEW_WORKTREE_MUTATED

    extra = _refs_extra(recovery_refs)
    after = take_snapshot(worktree, tolerated=tolerated, log_tolerated=True)
    # Artifacts too: one may change outside every role turn, during the call.
    if (
        after.git_state() != before.git_state()
        or after.ignore_sources != before.ignore_sources
        or _artifacts_beside_ledger(after) != _artifacts_beside_ledger(before)
    ):
        _round_failed("worktree_mutated", _CALL_MUTATED_DETAIL, backend, extra=extra)
    blocker = outcome.result.blocker
    reason = blocker.reason if blocker is not None else None
    details = blocker.details if blocker is not None else ""
    if reason in {CODEX_REVIEW_WORKTREE_MUTATED, READ_ONLY_ROLE_WROTE}:
        _round_failed("worktree_mutated", details, backend, extra=extra)
    _fail_unread_ticket(outcome, backend)
    verdict = outcome.verdict
    if verdict is None:
        _fail_without_verdict(
            details, backend=backend, backend_down=outcome.backend_down
        )
    _fail_failed_round(reason, verdict, details, backend)
    return verdict, reason


def _finish_round(
    *,
    backend: str,
    worktree: Path,
    before: TurnSnapshot,
    outcome: RoundOutcome,
    managed: ConfirmationRun | None,
    tolerated: frozenset[str],
    recovery_refs: list[str],
) -> None:
    """Map a completed round onto exit 4, exit 3, or the exit-0 verdict print."""
    verdict, reason = verified_verdict(
        backend=backend,
        worktree=worktree,
        before=before,
        outcome=outcome,
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )
    if managed is not None:
        managed.pin.check(worktree)
        if verdict.reviewed_sha != managed.pin.head:
            msg = "independent confirmation returned a verdict for a different HEAD"
            raise CwError(msg)
        # The receipt a later session needs to collect this verdict: the same
        # tally record-round refuses a would-be-clean round on.
        managed.fully_read = not unread_from_verdict(verdict).any
    click.echo(
        json.dumps(
            {
                "available": True,
                "backend": backend,
                "reviewed_sha": verdict.reviewed_sha,
                "result_blocker_reason": reason,
                "verdict": verdict.model_dump(mode="json"),
                **posted_fields(outcome),
            },
            indent=2,
        )
    )


@review.command(name="confirm")
@click.option(
    "--ticket-id", required=True, help="Ticket whose dev-queue row to review."
)
@click.option("--client", "-c", required=True, help="Client the ticket belongs to.")
@click.option(
    "--worktree",
    default=".",
    type=click.Path(path_type=Path, file_okay=False, exists=True),
    help="Worktree holding the branch under review.",
)
@click.option(
    "--default-branch",
    default=None,
    help="Branch the diff is taken against. Default: the client's default branch.",
)
@click.option(
    "--backend",
    type=click.Choice(_BACKENDS),
    default=_CODEX,
    show_default=True,
    help=(
        "Reviewer backend: codex (codex exec) or claude (claude -p, the "
        "independent confirm for a codex loop). The task lane's "
        "codex_review_per_role key picks one session per round (omitted or "
        "false) or one call per reviewer role (true)."
    ),
)
@click.option(
    "--model",
    default=None,
    help="Reviewer model. Default: the backend's own configured model.",
)
@click.option(
    "--reasoning-effort",
    default=None,
    help=(
        "Codex reasoning effort. Default: the codex default (high). "
        "Codex only; ignored with --backend claude."
    ),
)
@handle_errors
def review_confirm(
    ticket_id: str,
    client: str,
    worktree: Path,
    default_branch: str | None,
    backend: str,
    model: str | None,
    reasoning_effort: str | None,
) -> None:
    """Run one independent review round for TICKET (#2787, #2791).

    Runs a full review pass, with no fix loop, over --worktree on --backend
    (codex by default) and prints JSON on stdout. The task's lane decides how
    the pass runs. With codex_review_per_role omitted or false it is one
    session (codex: one turn per shard; claude: one claude -p call) that reads
    the ticket itself, runs one reviewer subagent per role and posts its own
    findings comment. With codex_review_per_role: true on the lane, or a client
    with review.engine set, it is one call per reviewer role, which posts
    nothing. Exit codes:

    0: the round ran to a verdict; prints {"available": true, "backend":
    <backend>, "reviewed_sha": ..., "result_blocker_reason": ..., "verdict":
    {...}}, and for a one-session round also "posted_comment_ids" (the comment
    ids the session reported) and "post_failure_reason" (null, or why a post
    failed or its ids could not be stored on the dev-queue row). A verdict is
    NOT a clean signal: result_blocker_reason decides what may be recorded.

    3: the backend is down (causes binary_missing, backend_error, crash);
    prints {"available": false, "backend": <backend>, "cause": ..., "detail":
    ...}. The only exit that means "backend unavailable".

    4: the round failed on a healthy backend (causes plan_missing_context,
    partial, reviewers_failed, worktree_mutated, discarded_findings, and the
    prompt-size rejections input_too_large and file_too_large); prints
    {"available": true, "backend": <backend>, "round_failed": true, "cause":
    ..., "detail": ...}, plus actual_chars, max_chars and file when known,
    and recovery_refs when a read-only guard pinned a reviewer's write.
    plan_missing_context means a one-session round could not read the ticket;
    it is not retry-eligible, and its detail names the failed tool, the lane
    key and what the harness must allow. Nothing is recorded on the
    convergence ledger. A codex diff over the prompt limit is reviewed in
    per-directory shards first.

    2: a usage error (missing or unknown option or backend). 1: a cw error
    (unknown ticket, unresolvable client, a ledger diff base that cannot be
    verified or back-filled) or an uncaught exception.

    With a convergence ledger the round diffs from its pinned diff_base; a
    ledger with none gets the live merge-base recorded first (#2800).

    The command itself posts nothing, changes no dev-queue status or stage and
    emits no session events. A one-session round's session posts its own
    findings comment, and the command stores the reported comment ids on the
    ticket's dev-queue rows, also when it exits 3 or 4; a failure to store them
    is logged and leaves the exit code unchanged. A per-role or engine round
    posts nothing and writes nothing to the row. The review runs with no
    deadline imposed by cw.
    """
    task, configured_base = resolve_round_inputs(
        ticket_id=ticket_id,
        client=client,
        worktree=worktree,
        default_branch=default_branch,
    )
    require_backend_binary(backend)
    # Before the before-snapshot: a back-fill writes the ledger (#2800), and
    # only what the reviewer does may count as a worktree change.
    confirmation_base = _confirmation_base(
        worktree=worktree,
        ticket_id=ticket_id,
        base_branch=configured_base,
    )
    tolerated = tolerated_paths(get_client(task.client))
    before = take_snapshot(worktree, tolerated=tolerated)
    managed = validate_managed_round(
        worktree, head=before.head, backend=backend, diff_base=confirmation_base
    )
    recovery_refs: list[str] = []
    outcome = run_backend_round(
        backend=backend,
        task=task,
        worktree=worktree,
        base_branch=configured_base,
        base_ref=confirmation_base,
        model=model,
        reasoning_effort=reasoning_effort,
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )
    _finish_round(
        backend=backend,
        worktree=worktree,
        before=before,
        outcome=outcome,
        managed=managed,
        tolerated=tolerated,
        recovery_refs=recovery_refs,
    )
