"""``cw review converge`` -- the clean-mode review convergence CLI (#2787).

The prose command files cannot own round state (the fix loop hands off across
sessions), so the converge-to-clean state machine is deterministic Python in
:mod:`cw.review_convergence`, persisted as a ledger at
``<worktree>/.cw/review-convergence.json``. This module defines the
``converge`` group and its ten ledger subcommands: ``config``, ``init``,
``suppress``, ``record-round``, ``confirm-failed``, ``status``,
``history-comment``, ``diff-base``, ``basis`` (#4112, read-only, in
:mod:`cw.cli.review.converge_basis`) and ``roster`` (#4113, read-only, in
:mod:`cw.cli.review.converge_roster`). Seven touch only the ledger and its
payloads; ``diff-base`` also fetches the default branch and runs ``git
merge-base`` to pin the review diff base (#2800). The tip commands
(``verify-tip``, ``finalize``) live in :mod:`cw.cli.review.converge_tip` and the
operator ingress (``operator-settle``) in :mod:`cw.cli.review.operator_settle`;
both import the group and the shared helpers from here, so this module imports
neither.

Only ``record-round`` emits an event: ``review.confirm_escalated`` when a
confirm round recorded over a repo review engine pass parks (#3042, the seam
in :mod:`cw.cli.review.converge_confirm`). A failure the operator can act on is a
:class:`~cw.exceptions.CwError` (one-line message, exit 1, nothing written); a
payload that does not validate prints ``field.path: message`` lines and exits 1,
the shape ``cw review check-voided`` uses.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import click
from pydantic import BaseModel, ConfigDict, model_validator

from cw._git import run_git
from cw.atomic import atomic_write_text
from cw.cli._base import handle_errors
from cw.cli.review._group import _parse_payload_or_exit, review
from cw.cli.review.commands import _utc_now_iso
from cw.cli.review.converge_confirm import (
    announce_confirm_park,
    file_confirm_deferrals,
    file_round_deferrals,
    identity_options,
    prepare_engine_confirm,
    round_ran_engine,
)
from cw.cli.review.converge_engine_defers import record_engine_defers
from cw.context_queue_metadata import base_branch_from_context
from cw.exceptions import CwError
from cw.models import CLAUDE_NATIVE_BACKEND, HOOK_CONTEXT_RELATIVE_PATH
from cw.models.client import DEFAULT_BLOCKING_MAX_CYCLES, DEFAULT_CLEAN_MAX_CYCLES
from cw.review_convergence import (
    CONFIRM_FAILURE_CAUSES,
    DECISION_STOP_CONFIRM_ESCALATED,
    DEFAULT_MERGE_TOLERATED_KEY,
    LEDGER_RELATIVE_PATH,
    LEDGER_STATUS_STOPPED,
    ResolvedBackend,
    RoundFinding,
    RoundInput,
    bind_confirm_verdict,
    confirm_blocker_fragment,
    consecutive_confirm_failures,
    converged_across_tolerated_merge,
    decide_verdict,
    engine_supported,
    fix_pending_across_base_merges,
    frozen_counts_from_verdict,
    is_managed_convergence_path,
    ledger_transaction,
    load_ledger,
    one_line,
    reconcile_for_init,
    record_confirm_failure,
    record_round,
    refresh_diff_base,
    render_history_comment,
    resolve_confirm_backend,
    round_input_findings,
    round_verdict_path,
    save_ledger,
    save_round_verdict,
    sentinel_review_fragment,
    shard_tally_from_verdict,
    status_summary,
    stop_summary,
    suppress_settled,
    tolerance_from_context,
    verify_round_basis,
)
from cw.review_engine.context import engine_from_review_obj
from cw.review_findings import ReviewVerdict

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cw.review_convergence import (
        ConfirmBackend,
        ConvergenceLedger,
        MergeTolerance,
        Reconciled,
    )

#: ``converge config``'s ``source`` when the context carries no ``review``
#: object (missing, unreadable, malformed, or written below schema 15), so
#: nothing says the client is clean. There is no ``fallback:`` value.
SOURCE_NO_REVIEW = "no_review_in_context"
SOURCE_CONTEXT = "context"

#: The first ``.claude/cw-context.json`` schema that carries a ``review`` object.
_REVIEW_CONTEXT_SCHEMA = 15
#: The backend ``init`` stamps into the ledger when the caller passes none:
#: the claude-native loop, spelled from the shared constant.
_DEFAULT_LOOP_BACKEND = CLAUDE_NATIVE_BACKEND
#: ``diff-base``'s branch when neither the option nor the context names one
#: (``ClientConfig.default_branch``'s own default).
_FALLBACK_DEFAULT_BRANCH = "main"
_PREP_PR_LEDGER_RELATIVE_PATH = Path(".cw/prep-pr-convergence.json")

DISPATCH_REFUSAL = (
    "clean-mode review runs only on a ticket dispatched through cw dev-queue "
    "(it needs a ticket id and a dev-queue row): enqueue it with "
    "`cw dev-queue add <ticket> -c <client> --lane <lane>` and let "
    "`cw dev-queue run` dispatch it"
)

_LEDGER_HELP = (
    "The convergence ledger. Default: .cw/review-convergence.json. Commands "
    "that take --worktree read a relative path from there."
)
_WORKTREE_HELP = "The worktree the ledger and the git state belong to."
_CONTEXT_HELP = "The cw context file the review settings are read from."
_LOOP_BACKEND_HELP = (
    "The review loop's own backend; picks the independent confirm backend."
)


def ledger_option[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """The shared ``--ledger`` option (default ``.cw/review-convergence.json``)."""
    return click.option(
        "--ledger",
        "ledger_rel",
        default=LEDGER_RELATIVE_PATH,
        show_default=True,
        type=click.Path(path_type=Path, dir_okay=False),
        help=_LEDGER_HELP,
    )(fn)


def worktree_option[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """The shared ``--worktree`` option (default ``.``)."""
    return click.option(
        "--worktree",
        default=Path(),
        show_default=True,
        type=click.Path(path_type=Path, file_okay=False),
        help=_WORKTREE_HELP,
    )(fn)


@review.group(name="converge")
def converge() -> None:
    """Clean-mode review convergence: ledger, rounds, stops (#2787)."""


def emit_json(body: object) -> None:
    """Print *body* as one indented JSON document."""
    click.echo(json.dumps(body, indent=2))


def load_ledger_or_none(path: Path) -> ConvergenceLedger | None:
    """The ledger at *path*, ``None`` when absent, a ``CwError`` when unreadable.

    ``load_ledger`` raises ``ValueError`` subclasses (pydantic's
    ``ValidationError``, ``UnicodeDecodeError``) on a corrupt file and
    ``OSError`` on an unreadable one; the operator gets one line, never a
    traceback.
    """
    try:
        return load_ledger(path)
    except (OSError, ValueError) as exc:
        msg = (
            f"cannot read the convergence ledger at {path}: "
            f"{type(exc).__name__}: {one_line(str(exc))}"
        )
        raise CwError(msg) from exc


def require_ledger(path: Path) -> ConvergenceLedger:
    """The ledger at *path*, or a ``CwError`` when none exists."""
    ledger = load_ledger_or_none(path)
    if ledger is None:
        msg = f"no convergence ledger at {path}; run 'cw review converge init' first"
        raise CwError(msg)
    return ledger


def git_stdout(argv: Sequence[str], worktree: Path) -> str:
    """Stripped stdout of ``git *argv`` in *worktree*, or a ``CwError``."""
    command = f"git {' '.join(argv)}"
    try:
        result = run_git(argv, cwd=worktree, capture_output=True)
    except OSError as exc:
        msg = f"{command} could not run in {worktree}: {exc}"
        raise CwError(msg) from exc
    if result.returncode != 0:
        msg = f"{command} failed in {worktree}: {one_line(result.stderr)}"
        raise CwError(msg)
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConvergenceConfig:
    """The clean-mode settings a cw context carries (plus where they came from)."""

    convergence: Literal["blocking", "clean"]
    max_cycles: int
    confirm_backend_configured: ConfirmBackend | None
    source: str
    ticket_id: str | None
    # #3039: the repo review engine's skill name, parsed only in clean mode, and
    # the reason a present but malformed engine object was refused (never a
    # fallback to the built-in roster).
    engine: str | None = None
    engine_error: str | None = None

    @property
    def is_clean(self) -> bool:
        """True in converge-to-clean mode, as ``ReviewConfig.is_clean``."""
        return self.convergence == "clean"

    @property
    def dispatch_refusal(self) -> str | None:
        """The run-start refusal for a clean client with no usable ticket id (R24)."""
        if not self.is_clean:
            return None
        if self.ticket_id is None or not self.ticket_id.strip():
            return DISPATCH_REFUSAL
        return None


def read_context(path: Path) -> dict[str, object] | None:
    """The context file as a JSON object, ``None`` for any unusable shape.

    Shared with :mod:`cw.cli.review.converge_tip` and :func:`merge_tolerance`
    below, which read the default branch and merge tolerance for
    ``verify-tip``, ``init`` and ``status`` (#2815, #2861).
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def context_review(context: dict[str, object] | None) -> dict[str, object] | None:
    """The ``review`` object of a schema-15-or-later context, else ``None``."""
    if context is None:
        return None
    schema = context.get("schema_version")
    review_obj = context.get("review")
    if not (
        isinstance(schema, int)
        and not isinstance(schema, bool)
        and schema >= _REVIEW_CONTEXT_SCHEMA
        and isinstance(review_obj, dict)
    ):
        return None
    return review_obj


def merge_tolerance(worktree: Path) -> MergeTolerance | None:
    """The #2815 merge tolerance *worktree*'s cw-context names, else ``None``.

    The one context-side reader ``verify-tip``, ``finalize``, ``init`` and
    ``status`` share; ``None`` (strict) for an unreadable context or any
    malformed tolerance field (see
    :func:`~cw.review_convergence.tolerance_from_context`).
    """
    context = read_context(worktree / HOOK_CONTEXT_RELATIVE_PATH)
    return tolerance_from_context(context, context_review(context))


def _configured_backend(value: object) -> ConfirmBackend | None:
    if value == "codex":
        return "codex"
    if value == "claude":
        return "claude"
    if value == "none":
        return "none"
    return None


def _cycles(value: object, *, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return default


def load_convergence_config(context_path: Path) -> ConvergenceConfig:
    """Read the review settings from *context_path*; never raises for its shape.

    A missing, unreadable, malformed or below-schema-15 context carries no
    ``review`` object, so nothing says the client is clean and it reads as
    ``blocking`` with source ``no_review_in_context``. A context that says
    ``clean`` is believed even when its other keys are odd (an unknown
    ``confirm_backend`` reads as unset), so a drifted context cannot silently
    downgrade a clean client to blocking.
    """
    context = read_context(context_path)
    raw_ticket = None if context is None else context.get("ticket_id")
    ticket_id = raw_ticket if isinstance(raw_ticket, str) else None
    review_obj = context_review(context)
    if review_obj is None:
        return ConvergenceConfig(
            "blocking", DEFAULT_BLOCKING_MAX_CYCLES, None, SOURCE_NO_REVIEW, ticket_id
        )
    backend = _configured_backend(review_obj.get("confirm_backend"))
    if review_obj.get("convergence") != "clean":
        return ConvergenceConfig(
            "blocking",
            _cycles(review_obj.get("max_cycles"), default=DEFAULT_BLOCKING_MAX_CYCLES),
            backend,
            SOURCE_CONTEXT,
            ticket_id,
        )
    engine, engine_error = engine_from_review_obj(review_obj)
    return ConvergenceConfig(
        "clean",
        _cycles(review_obj.get("max_cycles"), default=DEFAULT_CLEAN_MAX_CYCLES),
        backend,
        SOURCE_CONTEXT,
        ticket_id,
        engine=engine,
        engine_error=engine_error,
    )


def _config_report(config: ConvergenceConfig, loop_backend: str) -> dict[str, object]:
    resolved = resolve_confirm_backend(config.confirm_backend_configured, loop_backend)
    return {
        "convergence": config.convergence,
        "max_cycles": config.max_cycles,
        "confirm_backend": resolved.name,
        "confirm_backend_configured": config.confirm_backend_configured,
        "confirm_not_independent": resolved.not_independent,
        "loop_backend": loop_backend,
        "source": config.source,
        "ticket_id": config.ticket_id,
        "dispatch_refusal": config.dispatch_refusal,
        # #3039, #3216: the engine is reported only to an engine-capable review
        # lane (claude-native, codex). opencode and local see null.
        "engine": config.engine if engine_supported(loop_backend) else None,
        "engine_error": (
            config.engine_error if engine_supported(loop_backend) else None
        ),
    }


@converge.command(name="config")
@click.option(
    "--context",
    "context_path",
    default=HOOK_CONTEXT_RELATIVE_PATH,
    show_default=True,
    type=click.Path(path_type=Path),
    help=_CONTEXT_HELP,
)
@click.option(
    "--loop-backend",
    default=_DEFAULT_LOOP_BACKEND,
    show_default=True,
    help=_LOOP_BACKEND_HELP,
)
def converge_config(context_path: Path, loop_backend: str) -> None:
    """Print the review convergence settings for this session (#2787).

    Prints {convergence, max_cycles, confirm_backend, confirm_backend_configured,
    confirm_not_independent, loop_backend, source, ticket_id, dispatch_refusal}.
    `confirm_backend` is the resolved backend. `convergence` is `clean` whenever
    the context's `review.convergence` says so (source `context`). A missing,
    unreadable, malformed or below-schema-15 context carries no review object,
    so it reads as `blocking` with source `no_review_in_context`: this command
    never exits non-zero for a context shape, so a non-zero exit is always a cw
    fault.

    `dispatch_refusal` is non-null only for a clean client whose context has no
    usable ticket id (an interactive session, or `cw spawn
    --headless`): clean-mode review needs a ticket dispatched through
    `cw dev-queue`. The run-start guards read it; this command never refuses.
    """
    emit_json(_config_report(load_convergence_config(context_path), loop_backend))


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _init_report(reconciled: Reconciled) -> dict[str, object]:
    ledger = reconciled.ledger
    report: dict[str, object] = {
        "convergence": "clean",
        "status": ledger.status,
        "max_cycles": ledger.max_cycles,
        "confirm_backend": ledger.confirm_backend,
        "confirm_not_independent": ledger.confirm_not_independent,
        "reset_reason": reconciled.reset_reason,
    }
    if reconciled.default_merge_tolerated:
        report[DEFAULT_MERGE_TOLERATED_KEY] = True
    if reconciled.released is not None:
        report["released"] = reconciled.released.model_dump(mode="json")
    if ledger.status == LEDGER_STATUS_STOPPED:
        report["stop"] = stop_summary(ledger)
        report["reemitted"] = True
    return report


@converge.command(name="init")
@click.option("--ticket-id", required=True, help="The ticket this review belongs to.")
@click.option("--fork-point", required=True, help="The branch's fork point sha.")
@click.option(
    "--reviewed-sha",
    required=True,
    help="HEAD at the start of this session; also the Checkpoint 3a sha.",
)
@click.option(
    "--no-confirm",
    is_flag=True,
    default=False,
    help="Skip the independent confirm round (/prep-pr only).",
)
@click.option(
    "--context",
    "context_path",
    default=HOOK_CONTEXT_RELATIVE_PATH,
    show_default=True,
    type=click.Path(path_type=Path),
    help=_CONTEXT_HELP,
)
@click.option(
    "--loop-backend",
    default=_DEFAULT_LOOP_BACKEND,
    show_default=True,
    help=_LOOP_BACKEND_HELP,
)
@worktree_option
@ledger_option
@handle_errors
def converge_init(
    ticket_id: str,
    fork_point: str,
    reviewed_sha: str,
    no_confirm: bool,
    context_path: Path,
    loop_backend: str,
    worktree: Path,
    ledger_rel: Path,
) -> None:
    """Create or reconcile the convergence ledger, idempotently (#2787).

    A no-op in blocking mode. In clean mode it reads the review settings itself
    (the caller passes no backend) and reconciles the ledger at the start of
    every REVIEW session: a ledger for another ticket or fork point, or whose
    last round is no longer an ancestor of HEAD, is discarded and restarted
    (`reset_reason`); `max_cycles` is refreshed from the current config; a
    converged ledger whose HEAD moved reopens, except across a tolerated
    default-branch merge (the `verify-tip` rule, read from the worktree's
    cw-context; any loop backend), which keeps it converged and adds
    `default_merge_tolerated: true`; a stop on a new tip reopens as a new
    epoch; and a stop on the same tip is released only when it is
    operator-resolvable (a raised cap, an operator-action checklist, or every
    recurring finding operator-settled). Any other stop is re-emitted unchanged
    (`stop`, `reemitted: true`).

    --no-confirm is for /prep-pr only: the ledger records no confirm round.
    """
    config = load_convergence_config(context_path)
    if not config.is_clean:
        emit_json({"convergence": "blocking", "status": "noop"})
        return
    path = worktree / ledger_rel
    if no_confirm and ledger_rel != _PREP_PR_LEDGER_RELATIVE_PATH:
        msg = "--no-confirm is only valid with --ledger .cw/prep-pr-convergence.json"
        raise CwError(msg)
    existing = load_ledger_or_none(path)
    confirm = (
        ResolvedBackend("none", False)
        if no_confirm
        else resolve_confirm_backend(config.confirm_backend_configured, loop_backend)
    )
    reconciled = reconcile_for_init(
        existing,
        worktree=worktree,
        ticket_id=ticket_id,
        fork_point=fork_point,
        head_sha=reviewed_sha,
        max_cycles=config.max_cycles,
        loop_backend=loop_backend,
        confirm=confirm,
        now=_utc_now_iso(),
        tolerance=merge_tolerance(worktree),
    )
    if reconciled.ledger != existing:
        save_ledger(path, reconciled.ledger)
    emit_json(_init_report(reconciled))


# ---------------------------------------------------------------------------
# suppress
# ---------------------------------------------------------------------------


class _SuppressInput(BaseModel):
    """The ``suppress`` request: a verdict or a findings list, exactly one."""

    model_config = ConfigDict(extra="forbid")

    verdict: ReviewVerdict | None = None
    findings: list[RoundFinding] | None = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> _SuppressInput:
        if (self.verdict is None) == (self.findings is None):
            msg = "exactly one of 'verdict' or 'findings' is required"
            raise ValueError(msg)
        return self


@converge.command(name="suppress")
@click.argument("path")
@ledger_option
@handle_errors
def converge_suppress(path: str, ledger_rel: Path) -> None:
    """Stamp findings the ledger already settled, before adjudication (#2787).

    PATH is a file or '-'. Payload: {"verdict": <ReviewVerdict>} or
    {"findings": [<round finding>, ...]}, exactly one key.

    A resurfaced settled finding (settled by adjudication or by an operator
    `operator-settle`) is STAMPED, not removed: it keeps its place with outcome
    reject or defer and the stored rationale. In the verdict form `must_fix`
    and `blocking` are recomputed from the unstamped remainder; the frozen
    counts, `rejected_must_fix` and `run_failures_with_should_fix_discards` are
    untouched.

    Prints {"verdict"|"findings": ..., "adjudications": [...], "suppressed":
    <count>}. Append the adjudications verbatim to your ADJUDICATIONS array.
    """
    payload = _parse_payload_or_exit(path, _SuppressInput)
    ledger = require_ledger(ledger_rel)
    body: dict[str, object] = {}
    if payload.verdict is not None:
        verdict, adjudications = suppress_settled(ledger, payload.verdict)
        body["verdict"] = json.loads(verdict.model_dump_json())
    else:
        findings, adjudications = suppress_settled(ledger, payload.findings or [])
        body["findings"] = [f.model_dump(mode="json") for f in findings]
    body["adjudications"] = [a.model_dump(mode="json") for a in adjudications]
    body["suppressed"] = len(adjudications)
    emit_json(body)


# ---------------------------------------------------------------------------
# record-round
# ---------------------------------------------------------------------------


def _write_out_verdict(out: Path, verdict: ReviewVerdict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, verdict.model_dump_json(indent=2) + "\n")


def _alternate_verdict_output(
    out: Path | None, ledger: Path, round_number: int
) -> Path | None:
    if out is None:
        return None
    target = out.resolve()
    if target == round_verdict_path(ledger.resolve(), round_number):
        return None
    # A copy must not write a different worktree's canonical evidence without
    # holding its lock. The owning recorder is the only writer for that round.
    destination = out.parent.resolve() / out.name
    if any(is_managed_convergence_path(path) for path in (target, destination)):
        msg = "--out-verdict cannot overwrite managed convergence evidence"
        raise CwError(msg)
    return out


_DEFER_SHOULD_FIX_FLAG = "--defer-should-fix"


def _apply_defer_should_fix(payload: RoundInput) -> RoundInput:
    """*payload* with its verdict decided by :func:`decide_verdict` (#2806).

    A findings payload is already decided by its author, so the flag is a usage
    error there (exit 2, raised before the ledger is read or written).
    """
    if payload.verdict is None:
        msg = (
            f"{_DEFER_SHOULD_FIX_FLAG} needs a verdict payload; a findings "
            "payload carries its own outcomes"
        )
        raise click.UsageError(msg)
    rationale = (
        f"SHOULD_FIX from the {payload.backend} {payload.kind} round; "
        f"non-gating ({_DEFER_SHOULD_FIX_FLAG})"
    )
    return payload.model_copy(
        update={"verdict": decide_verdict(payload.verdict, rationale)}
    )


@converge.command(name="record-round")
@click.argument("path")
@click.option(
    "--out-verdict",
    default=None,
    type=click.Path(path_type=Path, dir_okay=False),
    help="Also write the round's verdict here (in addition to the ledger dir).",
)
@click.option(
    _DEFER_SHOULD_FIX_FLAG,
    "defer_should_fix",
    is_flag=True,
    default=False,
    help=(
        "Verdict payloads only: record each SHOULD_FIX as deferred (non-gating) "
        "and each dropped/unresolved MUST_FIX as fixed before recording."
    ),
)
@identity_options
@ledger_option
@handle_errors
def converge_record_round(
    path: str,
    out_verdict: Path | None,
    defer_should_fix: bool,
    client: str | None,
    ticket: str | None,
    ledger_rel: Path,
) -> None:
    """Record one review round and print the decision (#2787).

    PATH is a file or '-'. Payload: {kind: loop|confirm, backend, reviewed_sha,
    roster, and exactly one of verdict (a ReviewVerdict) or findings (a list of
    round findings)}. Prints the round report; obey its `decision`.

    A verdict payload is read by the engine: a would-be-clean round whose
    verdict carries a mechanically rejected MUST_FIX or a reviewer failure that
    discarded findings is refused (`unread_findings:`), and so is one with a
    role that failed outright (`failed_role:`) or a shard of a sharded round
    that not every role reviewed (`unreviewed_shard:`, #2864). A sharded
    verdict's shard count and reviewed shards are stored on the round. Any
    refusal, a confirm round at
    the wrong sha or backend, an undecided finding or an unreadable ledger
    exits 1 with `Error: ...` and records nothing: no ledger write, no
    round-verdict file, no --out-verdict file.

    A verdict payload also persists the verdict as round-<n>-verdict.json
    beside the ledger, which each fix cycle's verify-fixes reads back. The
    ledger is written last, as the commit point: if the command dies between
    the files and the ledger, re-running the same payload rewrites the files at
    the same names and then commits the round.

    --defer-should-fix (verdict payloads only, #2806) first decides every
    accepted finding the way the codex confirm gate does: a SHOULD_FIX not
    already rejected or deferred becomes deferred (non-gating, the rationale
    names the round's backend and kind) and a dropped/unresolved MUST_FIX
    becomes fixed. The decided verdict is what round-<n>-verdict.json holds.
    With a findings payload the flag exits 2 and records nothing.

    An optional `basis` echoes the `converge basis` output for a built-in loop
    round. It is re-derived before anything is written; a mismatch exits 1 with
    `basis no longer matches the convergence ledger; rerun review` and records
    nothing (#4112).

    A loop round whose verdict came from the repo review engine alone (every
    `agents_run` role is the engine's) is stored with `engine: true` (#3042).
    The confirm round right after such a clean round is decided in code, with
    no adjudication: a findings payload there exits 1 and records nothing; a
    verdict payload's SHOULD_FIX findings are deferred and filed as review
    debt (-c/--ticket override the cw-context identity) before the ledger is
    saved, and a new MUST_FIX or a never-deferrable coverage/acceptance
    SHOULD_FIX parks with `decision: stop_confirm_must_fix` (exit 0), prints
    `friction: confirm_escalated: <reason> round=<n>` and records a
    `review.confirm_escalated` event after the save.

    An engine loop round whose SHOULD_FIX findings are all `defer` also records
    their fingerprints on the dev-queue row at the reviewed head (best-effort,
    #3625), so the review attestation can reconcile the round's FAIL summary.
    """
    payload = _parse_payload_or_exit(path, RoundInput)
    if defer_should_fix:
        payload = _apply_defer_should_fix(payload)
    ledger = require_ledger(ledger_rel)
    payload = prepare_engine_confirm(payload, ledger)
    engine = round_ran_engine(payload)
    # #4112: a built-in loop round's echoed basis is re-derived here, before the
    # transaction (ancestry runs git, and ADR-0019 forbids that under the lock).
    basis = verify_round_basis(
        None if payload.kind != "loop" or engine else payload.basis,
        ledger,
        worktree=Path(),
        head=payload.reviewed_sha,
    )
    findings, unread = round_input_findings(payload)
    frozen = (
        None if payload.verdict is None else frozen_counts_from_verdict(payload.verdict)
    )
    shard_count, shards_reviewed = (
        (1, 1) if payload.verdict is None else shard_tally_from_verdict(payload.verdict)
    )
    now = _utc_now_iso()
    updated, report = record_round(
        ledger,
        kind=payload.kind,
        backend=payload.backend,
        reviewed_sha=payload.reviewed_sha,
        findings=findings,
        roster=payload.roster,
        now=now,
        unread=unread,
        frozen=frozen,
        shard_count=shard_count,
        shards_reviewed=shards_reviewed,
        engine=engine,
        engine_review=payload.verdict.engine_review if payload.verdict else None,
        basis=basis,
    )
    out = (
        None
        if payload.verdict is None
        else _alternate_verdict_output(out_verdict, ledger_rel, report.round)
    )
    # File the confirm deferrals before the commit point, so a re-run dedupes.
    file_confirm_deferrals(ledger, payload, findings, client, ticket, now=now)
    file_round_deferrals(ledger, payload, findings, now=now)
    record_engine_defers(payload, findings, client, ticket, now=now)
    # The ledger write is the commit point and comes last. The verdict files are
    # derived data named by the round number the ledger is about to assign, so a
    # crash before the commit leaves only files the next call rewrites at the
    # same names from the same ledger state (idempotent re-run); no reader
    # resolves a round the ledger does not list.
    with ledger_transaction(ledger_rel) as locked:
        if require_ledger(locked) != ledger:
            msg = "convergence ledger changed while recording the round; retry"
            raise CwError(msg)
        if payload.verdict is not None:
            save_round_verdict(locked, report.round, payload.verdict)
            updated = bind_confirm_verdict(updated, report.round, payload.verdict)
            if out is not None:
                _write_out_verdict(out, payload.verdict)
        save_ledger(locked, updated)
    announce_confirm_park(updated, report, client, ticket)
    click.echo(report.model_dump_json(indent=2))


# ---------------------------------------------------------------------------
# confirm-failed
# ---------------------------------------------------------------------------

_CAUSE_HELP = (
    f"Why the confirm backend failed ({', '.join(CONFIRM_FAILURE_CAUSES)}, ...)."
)


@converge.command(name="confirm-failed")
@click.option("--cause", required=True, help=_CAUSE_HELP)
@click.option("--detail", default="", help="What the backend reported.")
@click.option(
    "--client",
    "-c",
    default=None,
    help="Client name, only to fill the requeue hint in the blocker.",
)
@ledger_option
@handle_errors
def converge_confirm_failed(
    cause: str, detail: str, client: str | None, ledger_rel: Path
) -> None:
    """Record a confirm-backend outage and print the exit to take (#2787).

    Prints {"decision": "stop_confirm_unavailable" | "stop_confirm_escalated",
    "consecutive": <n>, "blocker": <sentinel blocker>, "review": <sentinel
    review fragment>}. `stop_confirm_unavailable` is the uncharged
    `confirm_backend_unavailable` park. The fourth same-cause failure at one
    sha with no round recorded between them is `stop_confirm_escalated`, an
    `agent_block` outside the uncharged class. The cap lives in the engine, so
    obey `decision`.

    Adds no round and changes no counter: the ledger stays awaiting_confirm at
    the same sha. Only a backend-down cause belongs here; a content-level round
    failure on a healthy backend records nothing.
    """
    ledger = require_ledger(ledger_rel)
    updated, report = record_confirm_failure(
        ledger, cause=cause, detail=detail, now=_utc_now_iso()
    )
    escalated = report.decision == DECISION_STOP_CONFIRM_ESCALATED
    save_ledger(ledger_rel, updated)
    emit_json(
        {
            "decision": report.decision,
            "consecutive": consecutive_confirm_failures(updated, cause=cause),
            "blocker": confirm_blocker_fragment(
                updated, escalated=escalated, client=client
            ),
            "review": sentinel_review_fragment(updated),
        }
    )


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@converge.command(name="status")
@worktree_option
@ledger_option
@handle_errors
def converge_status(worktree: Path, ledger_rel: Path) -> None:
    """Print where the convergence ledger stands and what to do next (#2787).

    Prints status, next_action (loop_round, confirm, fix, done, stopped),
    checkpoint_3a_sha, the frozen cycle-0 counts, fix_cycles_used,
    next_fix_cycle, max_cycles, roster, awaiting_confirm_sha, last_clean_sha,
    `stop` ({reason, identities, settle_payload, releasable, release_hint},
    null unless stopped), releases and sentinel_review. A resumed session obeys
    `next_action` rather than assuming where it left off. A converged ledger
    whose HEAD moved past `last_clean_sha` by tolerated default-branch merges
    only (the `verify-tip` rule) reports `done` and adds
    `default_merge_tolerated: true`.

    A dirty last round whose HEAD moved past its reviewed sha only by merges of
    the context's base branch, hand-resolved merges included, still reports
    `fix`; `default_merge_tolerance` does not affect this.
    """
    ledger = require_ledger(worktree / ledger_rel)
    head_sha = git_stdout(["rev-parse", "HEAD"], worktree)
    tolerated = converged_across_tolerated_merge(
        ledger,
        worktree=worktree,
        head_sha=head_sha,
        tolerance=merge_tolerance(worktree),
    )
    base = base_branch_from_context(read_context(worktree / HOOK_CONTEXT_RELATIVE_PATH))
    pending = fix_pending_across_base_merges(
        ledger, worktree=worktree, head_sha=head_sha, base_branch=base
    )
    emit_json(
        status_summary(
            ledger,
            head_sha=head_sha,
            default_merge_tolerated=tolerated,
            fix_pending_across_merge=pending,
        )
    )


# ---------------------------------------------------------------------------
# diff-base
# ---------------------------------------------------------------------------


def _default_branch(context_path: Path, option: str | None) -> str:
    """``--default-branch``, else the context's merge base, else main.

    The merge base is :func:`~cw.context_queue_metadata.base_branch_from_context`:
    the row's base (v23 ``base_branch``) or, on a v22 context, the client's
    ``origin_main_branch`` as ``cw`` stamped it at spawn. Any other shape (no
    context, no usable key, a non-string or empty value) falls back to ``main``.
    """
    if option:
        return option
    return (
        base_branch_from_context(read_context(context_path)) or _FALLBACK_DEFAULT_BRANCH
    )


@converge.command(name="diff-base")
@click.option(
    "--default-branch",
    default=None,
    help=(
        "The branch to diff against. Default: the context file's base_branch "
        "(else origin_main_branch), else main."
    ),
)
@click.option(
    "--context",
    "context_path",
    default=HOOK_CONTEXT_RELATIVE_PATH,
    show_default=True,
    type=click.Path(path_type=Path),
    help=_CONTEXT_HELP,
)
@worktree_option
@ledger_option
@handle_errors
def converge_diff_base(
    default_branch: str | None, context_path: Path, worktree: Path, ledger_rel: Path
) -> None:
    """Pin the review diff base: the merge-base with the default branch (#2800).

    Fetches origin/<default>, computes `git merge-base origin/<default> HEAD`,
    stores it in the ledger as `diff_base` when it changed, and prints
    {diff_base, default_branch, previous, changed}. Loop rounds,
    `cw review consolidate --base` and `cw review confirm` all diff from this one
    value; the fork point stays the ledger's identity key. Re-run it after any
    commit or merge. Exit 1 when there is no ledger or the fetch or merge-base fails.
    """
    path = worktree / ledger_rel
    ledger = require_ledger(path)
    branch = _default_branch(context_path, default_branch)
    diff_base = refresh_diff_base(worktree, branch)
    previous = ledger.diff_base
    changed = previous != diff_base
    if changed:
        save_ledger(path, ledger.model_copy(update={"diff_base": diff_base}))
    emit_json(
        {
            "diff_base": diff_base,
            "default_branch": branch,
            "previous": previous,
            "changed": changed,
        }
    )


# ---------------------------------------------------------------------------
# history-comment
# ---------------------------------------------------------------------------


@converge.command(name="history-comment")
@click.option(
    "--out",
    "out",
    required=True,
    type=click.Path(path_type=Path, dir_okay=False),
    help="Where to write the '## Review Convergence History' comment.",
)
@ledger_option
@handle_errors
def converge_history_comment(out: Path, ledger_rel: Path) -> None:
    """Write the convergence history tracker comment (#2787).

    Writes the file only when the ledger holds rounds, and prints
    {"written": <bool>, "out": <path>}. A stopped ledger's comment also names
    the stop, what releases it and a ready-to-paste `operator-settle` payload.
    """
    ledger = load_ledger_or_none(ledger_rel)
    written = ledger is not None and bool(ledger.rounds)
    if ledger is not None and written:
        stop_reason = (
            ledger.stop_reason if ledger.status == LEDGER_STATUS_STOPPED else None
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out, render_history_comment(ledger, stop_reason))
    emit_json({"written": written, "out": str(out)})
