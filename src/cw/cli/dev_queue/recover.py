"""The ``cw dev-queue`` recovery verbs: ``recover-red-pr`` and
``recover-plan-scope-drift``.

``recover-red-pr`` (#2945) is the recovery path for the
``shipped_pr_checks_failed`` page (``cw.shipped_pr_signal``): re-read the live
PR, build head-pinned CI-failure feedback with the shared synthesizer, disarm
auto-merge (verified by read-back) and regress the COMPLETED row to impl through
the same ``_stage_regress`` the operator ``--regress`` uses, so the fix passes
REVIEW again before finalize can re-arm auto-merge. No queue state is
hand-edited.

``recover-plan-scope-drift`` (#4042) recovers an adopted row parked
``plan_scope_drift`` at IMPL with zero file grants, through
:func:`cw.dev_queue.scope_recovery.recover_plan_scope_drift`. An authorized
external queue supervisor may invoke it, with no confirmation prompt, while the
normal dispatch loop is healthy; a dispatch worker and a stale or unverifiable
loop are refused. The signature of a returned plan is a separate act, the
operator's ``cw dev-queue approve``. Order: format checks and the worker
refusal; the lockless replay lookup (a replay reads no config, gh or git, and
passes the loop guard only if it still has something to write); otherwise the
loop guard, the strict config, the repository slug and the actor.
"""

from __future__ import annotations

import json
import logging
import shlex
from typing import TYPE_CHECKING, Final, get_args

import click
import yaml

from cw._git import FULL_COMMIT_ID_RE
from cw.cli._base import handle_errors
from cw.cli._worker_guard import refuse_inside_dispatch_worker
from cw.config import get_client, get_effective_client, load_orchestrator_config
from cw.dev_queue import (
    classify_requeue_live_session_error,
    load_dev_queue,
    resolve_client,
)
from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.red_pr_recovery import recover_red_pr_ticket
from cw.dev_queue.scope_drift_guard import PARK_CHANGED
from cw.dev_queue.scope_recovery import (
    RecoveryRequest,
    lookup_replay,
    recover_plan_scope_drift,
)
from cw.dev_queue.scope_recovery_state import (
    ScopeRecoveryNotAppliedError,
    is_recovery_park_token,
)
from cw.exceptions import CwError, RequeueLiveSessionError
from cw.models.scope_recovery import ScopeRecoveryAction
from cw.native_daemon import get_native_daemon_client
from cw.operator_identity import resolve_actor_or_empty
from cw.scope_recovery_facts import read_recovery_facts
from cw.shipped_pr_recovery import prepare_red_pr_recovery
from cw.stage_verification.impl_gates import measure_installed_scope
from cw.ticket_view import ViewSources

from ._group import dev_queue
from ._loop_warning import require_dispatch_loop_safe
from ._requeue_echo import echo_requeue_outcome
from .approve import client_repo_slug
from .show import echo_resulting_row

if TYPE_CHECKING:
    from cw.dev_queue.red_pr_recovery import RedPrRecovery
    from cw.dev_queue.scope_recovery import RecoveryResult
    from cw.models import ClientConfig, OrchestratorConfig

_log = logging.getLogger(__name__)

_RECOVER_REASON = "cli_recover_red_pr"

_IN_WORKER_MSG: Final = (
    "dev-queue recover-plan-scope-drift is an operator verb: a dispatched worker"
    " must not recover its own park"
)
_LOOP_SUBJECT: Final = "a plan scope drift recovery"
_HEAD_FORMAT_MSG: Final = "--expected-head must be a full lowercase commit ID"
_PARK_FORMAT_MSG: Final = (
    "--expected-park must be a recovery park token (recovery-<64 hex>)"
)


def _warn_row_write_refused(recovery: RedPrRecovery) -> None:
    """Audit the disarm that happened before the locked row write refused."""
    _log.warning(
        "recover-red-pr: row write refused pr_url=%s was_armed=%s disarmed=True"
        " outcome=row_write_refused",
        recovery.pr_url,
        recovery.was_armed,
    )


def _locked_step(
    ticket_id: str, client: str, recovery: RedPrRecovery
) -> dict[str, str | bool | int]:
    """The locked row write; a refusal after the disarm is audited and re-raised."""
    try:
        return recover_red_pr_ticket(
            ticket_id,
            client,
            recovery,
            native_daemon=get_native_daemon_client(),
        )
    except RequeueLiveSessionError as exc:
        _warn_row_write_refused(recovery)
        _tag, message = classify_requeue_live_session_error(exc)
        note = (
            f"auto-merge on {recovery.pr_url} is already disarmed but the row was"
            " not changed; finalize re-arms it after review, so a retry is safe"
            " once the session is gone"
        )
        full = f"{message}\n{note}"
        raise click.ClickException(full) from exc
    except CwError:
        _warn_row_write_refused(recovery)
        raise


@dev_queue.command(name="recover-red-pr")
@click.argument("ticket_id", metavar="TICKET")
@click.option("--client", "-c", default=None, help="Client name.")
@handle_errors
def dev_queue_recover_red_pr(ticket_id: str, client: str | None) -> None:
    """Recover a shipped PR whose required check failed.

    Disarms auto-merge on the PR (verified by read-back from GitHub), then
    regresses the COMPLETED row to impl with head-pinned CI-failure feedback.
    The PR stays disarmed until finalize re-arms it after the recovered commit
    passes review; do not re-arm it by hand (gh pr merge --auto) before then.
    """
    config = load_orchestrator_config()
    resolved = resolve_client(ticket_id, config, client)
    task = _find_ticket(load_dev_queue(), ticket_id, resolved)
    recovery = prepare_red_pr_recovery(task, get_client(resolved))
    result = _locked_step(ticket_id, resolved, recovery)
    echo_requeue_outcome(
        ticket_id,
        resolved,
        result,
        reason=_RECOVER_REASON,
        extra_payload={
            "pr_url": recovery.pr_url,
            "head_sha": recovery.head_sha,
            "failing_checks": list(recovery.checks),
            "was_armed": recovery.was_armed,
            "disarmed": True,
        },
    )
    click.echo(
        f"PR {recovery.pr_url} is now disarmed; finalize re-arms auto-merge"
        " after the recovered commit passes review."
    )


# -- recover-plan-scope-drift ----------------------------------------------------


def _check_formats(expected_head: str, expected_park: str) -> None:
    if not FULL_COMMIT_ID_RE.fullmatch(expected_head):
        raise click.UsageError(_HEAD_FORMAT_MSG)
    if not is_recovery_park_token(expected_park):
        raise click.UsageError(_PARK_FORMAT_MSG)


def _recovery_config(client: str) -> tuple[OrchestratorConfig, ClientConfig]:
    """The strictly loaded orchestrator config and *client*'s effective config.

    Strict and non-creating: an unreadable config or an unknown client refuses,
    and reading it never bootstraps a file.
    """
    try:
        config = load_orchestrator_config(create=False, strict_root=True)
        return config, get_effective_client(client)
    except (CwError, OSError, ValueError, yaml.YAMLError) as exc:
        raise ScopeRecoveryNotAppliedError(PARK_CHANGED) from exc


def _recover(
    ticket_id: str, client: str, request: RecoveryRequest
) -> tuple[RecoveryResult, OrchestratorConfig | None]:
    """Replay or apply *request*; the config is None when a replay answered."""
    replay = lookup_replay(ticket_id, client, request)
    config, repo, actor = None, None, ""
    if replay is None:
        require_dispatch_loop_safe(_LOOP_SUBJECT)
        config, client_cfg = _recovery_config(client)
        repo = client_repo_slug(client)
        actor = resolve_actor_or_empty(
            client_cfg,
            context=f"recover-plan-scope-drift {ticket_id} ({client})",
        )
    elif replay.needs_write:
        require_dispatch_loop_safe(_LOOP_SUBJECT)
    # bounded=True (#2501): operator command; only reads precede the lock.
    result = recover_plan_scope_drift(
        ticket_id,
        client,
        request,
        read_facts=read_recovery_facts,
        repo=repo,
        actor=actor,
        native_daemon=get_native_daemon_client(),
        meter=measure_installed_scope,
        bounded=True,
    )
    return result, config


def _refusal_message(
    ticket_id: str, client: str, exc: ScopeRecoveryNotAppliedError
) -> str:
    """Why nothing changed, and what to do about it."""
    lead = f"Plan scope drift recovery not applied ({exc.reason}); nothing changed."
    if exc.reason == "live_session":
        return (
            f"{lead} A session for this ticket is live:"
            f" {', '.join(exc.session_ids)}. Recovery never stops a session. After"
            " it finishes, close it with"
            f" `cw spawn close {exc.session_ids[0]}` (never --requeue) and re-read"
            " show."
        )
    if exc.reason == "roster_unreadable":
        return (
            f"{lead} The daemon roster cannot be read, so a live session cannot be"
            " ruled out. Fix the roster and retry."
        )
    message = (
        f"{lead} Re-read the row with `cw dev-queue show {shlex.quote(ticket_id)}"
        f" -c {shlex.quote(client)} --json`."
    )
    if exc.replan_available:
        message += " Reviewed replan remains available: --action replan."
    return message


def _payload(result: RecoveryResult) -> dict[str, object]:
    """The machine-readable line for *result*, in its fixed key order."""
    payload: dict[str, object] = {
        "scope_recovery": result.outcome,
        "changed": result.changed,
    }
    if result.outcome == "stale":
        payload["reason"] = result.stale_reason
    else:
        payload["event_recorded"] = result.event_recorded
    if result.outcome != "applied":
        payload["current"] = {
            "status": result.current.status.value,
            "stage": result.current.stage.value,
            "blocked_reason": result.current.blocked_reason,
        }
    payload["receipt"] = result.receipt.model_dump(mode="json")
    return payload


def _warn_leftovers(ticket_id: str, client: str, result: RecoveryResult) -> None:
    """Say on stderr what still holds the row after the transition."""
    archive = result.archive
    if archive is not None:
        click.echo(
            "Archive of the returned plan files is incomplete"
            f" ({', '.join(archive.names)}: {archive.cause}); resolve it and re-run"
            " this command. A pending row is also finished at its next claim.",
            err=True,
        )
    number = result.held_prerequisite
    if number is not None:
        click.echo(
            f"Merge prerequisite PR #{number} still holds the row; if it closed"
            " unmerged, release it with `cw dev-queue prerequisite"
            f" {shlex.quote(ticket_id)} -c {shlex.quote(client)} --pr {number}"
            " --remove`.",
            err=True,
        )


def _echo_recovery(
    ticket_id: str,
    client: str,
    result: RecoveryResult,
    config: OrchestratorConfig | None,
) -> None:
    """Print *result*; a stale receipt exits non-zero.

    Raises:
        CwError: the token names a transition that is only history now.
    """
    click.echo(json.dumps(_payload(result)))
    if result.outcome == "stale":
        msg = (
            "This receipt is history; it authorizes nothing now"
            f" ({result.stale_reason}). Nothing changed."
        )
        raise CwError(msg)
    if result.outcome == "applied":
        receipt = result.receipt
        click.echo(
            f"Recovery {receipt.action} applied to {ticket_id} ({client}):"
            f" {receipt.from_stage.value} -> {receipt.to_stage.value}. No files"
            " were granted."
        )
    _warn_leftovers(ticket_id, client, result)
    if result.outcome == "applied":
        # Rendering the result must not bootstrap an absent config.
        sources = ViewSources() if config is None else ViewSources(config=config)
        echo_resulting_row(ticket_id, client, sources=sources)


@dev_queue.command(name="recover-plan-scope-drift")
@click.argument("ticket_id", metavar="TICKET")
@click.option("--client", "-c", "client", required=True, help="Client name.")
@click.option(
    "--action",
    type=click.Choice(get_args(ScopeRecoveryAction)),
    required=True,
    help=(
        "replan: return to planning with a new signature. retry-original-plan:"
        " re-run impl on the unchanged approved plan."
    ),
)
@click.option(
    "--expected-head",
    required=True,
    help="Require this exact adopted PR head (full lowercase commit ID).",
)
@click.option(
    "--expected-park",
    required=True,
    help=(
        "Require this park: scope_decision.recovery.park_token from dev-queue"
        " show --json."
    ),
)
@handle_errors
def dev_queue_recover_plan_scope_drift(
    ticket_id: str,
    client: str,
    action: ScopeRecoveryAction,
    expected_head: str,
    expected_park: str,
) -> None:
    """Recover an adopted row parked plan_scope_drift at impl without granting
    any file. --action replan returns it to the plan stage; it passes plan again
    only when `cw dev-queue approve` signs a freshly reviewed plan. --action
    retry-original-plan re-runs impl on the unchanged approved plan, only after
    its recorded external blocker merged. Read --expected-park from
    scope_decision.recovery in `cw dev-queue show --json`. Queue-supervisor verb;
    refused inside a dispatch worker.
    """
    _check_formats(expected_head, expected_park)
    refuse_inside_dispatch_worker(_IN_WORKER_MSG)
    request = RecoveryRequest(action, expected_head, expected_park)
    try:
        result, config = _recover(ticket_id, client, request)
    except ScopeRecoveryNotAppliedError as exc:
        click.echo(json.dumps({"scope_recovery": "not_applied", "reason": exc.reason}))
        raise CwError(_refusal_message(ticket_id, client, exc)) from exc
    _echo_recovery(ticket_id, client, result, config)
