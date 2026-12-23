"""``cw guided offer|preview|apply|undo``: automate stages after a complete run (#4424).

``offer`` re-reads the live state of a finished ``/guided-issue`` run and claims
its one offer. ``preview`` shows the ``clients.yaml`` diff for a choice of stages.
The session may run both, and neither changes a setting. ``apply`` saves exactly
the previewed diff and ``undo`` restores it. A person runs those two: they are
refused inside a dispatch worker, and the skill never runs them (ADR-0020,
ADR-0027). The edit itself is in :mod:`cw.guided_automation`.

``offer`` needs the ticket's worktree as its cwd. ``preview`` and ``apply`` find
that worktree from the ticket, because the offer record is kept there. ``undo``
reads a per-client record and needs no worktree.
"""

from __future__ import annotations

import shlex
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import click

from cw.cli._base import handle_errors
from cw.cli._worker_guard import refuse_inside_dispatch_worker
from cw.cli.config_cmds import _emit_lane_config_changed
from cw.cli.config_stops import client_stops
from cw.cli.guided import (
    _FINALIZE,
    _ORIGIN,
    _PHASES,
    _client_option,
    _completed_pr,
    _emit,
    _git,
    _load_state,
    _own_worktree,
    _save_state,
    _state_lock,
    _target,
    _ticket_id,
    _tips,
    guided,
)
from cw.config import get_client, load_orchestrator_config
from cw.exceptions import CwError
from cw.guided_automation import STAGES, apply, propose, undo, work_in_flight
from cw.onboarding import (
    VALUE_FALSE,
    VALUE_UNREADABLE,
    MergeOutcome,
    inspect_merge_setting,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from cw.cli.guided import GuidedState, _Target, _Tips
    from cw.gh import BranchPr
    from cw.guided_automation import Change
    from cw.models import ClientConfig

_LOCAL = "local"
_CHOICES: Final = (
    *((stage, ["--automate", stage]) for stage in STAGES),
    ("all", ["--all"]),
    ("keep", ["--keep"]),
)
_APPLY_IN_WORKER = (
    "cw guided apply saves an operator's settings choice and is refused inside a"
    " dispatch worker."
)
_UNDO_IN_WORKER = (
    "cw guided undo changes operator settings and is refused inside a dispatch worker."
)


# --- offer ------------------------------------------------------------------------


def _require_recorded(state: GuidedState) -> None:
    """Refuse a partial run, naming each phase that was not recorded."""
    recorded = state.model_dump()
    if state.result is None:
        recorded["intake"] = None
    missing = [
        phase
        for phase in _PHASES
        if recorded[phase] is None
        and not (phase == _FINALIZE and state.result == _LOCAL)
    ]
    if missing:
        msg = f"the run is not complete: {', '.join(missing)} not recorded"
        raise CwError(msg)


def _require_reviewed_tip(target: _Target, tips: _Tips, reviewed: str | None) -> None:
    """Refuse a local result whose branch moved here or on origin since Review."""
    ref = f"refs/heads/{target.branch}"
    listed = _git(target.repo, "ls-remote", "origin", ref).split()
    if not (listed and reviewed == tips.local == listed[0]):
        msg = (
            f"the reviewed commit of {target.branch} is not its current tip locally"
            " and on origin"
        )
        raise CwError(msg)


def _claim(worktree: Path, stamp: str) -> str | None:
    """Claim the run's one offer; return the earlier claim when there is one."""
    with _state_lock(worktree):
        state = _load_state(worktree)
        if state.offered is None:
            _save_state(worktree, state.model_copy(update={"offered": stamp}))
        return state.offered


def _handoff(target: _Target, tips: _Tips, pr: BranchPr | None) -> dict[str, object]:
    branch = target.branch
    spread = f"{tips.base_ref}...{tips.local}"
    return {
        "branch": branch,
        "base": tips.base,
        "tip": tips.local,
        "diff_stat": _git(target.repo, "diff", "--stat", spread),
        "pr_url": None if pr is None else pr.url,
        "pr_number": None if pr is None else pr.number,
        "pr_state": None if pr is None else pr.state,
        "diff_command": f"git diff {_ORIGIN}{tips.base}...{branch}",
        "merge_command": f"git merge {branch}" if pr is None else None,
    }


def _merge_policy(repo: Path, base: str) -> dict[str, object]:
    """Whether the repository's setting says a human merges (ADR-0026)."""
    # shared=True: the client is registered, so this only reads a setting.
    found = inspect_merge_setting(repo, default_branch=base, shared=True)
    failed = found.outcome is MergeOutcome.FAILED
    value = VALUE_UNREADABLE if failed else found.value
    verified = value == VALUE_FALSE
    warning = (
        "Warning: cw could not verify that a human merges in this repository"
        f" (pr.auto_merge is `{value}`, not false). Automating these stages does not"
        " change that setting, and a future pull request could merge without you."
    )
    return {
        "auto_merge": value,
        "verified": verified,
        "warning": None if verified else warning,
    }


@guided.command("offer")
@click.argument("ticket")
@_client_option
@handle_errors
def guided_offer(ticket: str, client: str) -> None:
    """Claim the one automation offer for TICKET's complete guided run.

    Run it from the ticket's worktree. It changes no setting.
    """
    cfg = get_client(client)
    target = _target(ticket, cfg)
    worktree = _own_worktree(target)
    header: dict[str, object] = {"ticket": _ticket_id(ticket), "client": client}
    state = _load_state(worktree)
    if state.offered is not None:
        _emit({"status": "already_offered", **header, "offered_at": state.offered})
        return
    _require_recorded(state)
    again = f"run cw guided offer {_ticket_id(ticket)} -c {client} again once"
    tips = _tips(target)
    pr: BranchPr | None = None
    if state.result == _LOCAL:
        _require_reviewed_tip(target, tips, state.review)
    else:
        pr = _completed_pr(
            target,
            tips,
            recorded=state.finalize,
            closed="can be offered automation",
            retry=f"{again} every required check has finished green.",
        )
    blocking = work_in_flight(client)
    if blocking["rows"] or blocking["sessions"]:
        while_open = "" if pr is None else ", while the pull request is still open"
        message = (
            f"Work is in flight for client '{client}', so automation is not offered"
            f" yet. The offer is not used up: {again} these rows and sessions have"
            f" ended{while_open}."
        )
        _emit({"status": "not_yet", **header, "blocking": blocking, "message": message})
        return
    # Everything that can fail is read before the claim, so an error costs no offer.
    payload = {
        "status": "offered",
        **header,
        "result": state.result,
        "handoff": _handoff(target, tips, pr),
        "merge_policy": _merge_policy(target.repo, tips.base),
        "stops": client_stops(cfg, load_orchestrator_config(create=False)),
        "choices": [
            {"id": name, "preview_args": args, "selected": False}
            for name, args in _CHOICES
        ],
    }
    earlier = _claim(worktree, datetime.now(UTC).isoformat(timespec="seconds"))
    if earlier is not None:
        payload = {"status": "already_offered", **header, "offered_at": earlier}
    _emit(payload)


# --- preview and apply ------------------------------------------------------------


_automate_option = click.option(
    "--automate",
    multiple=True,
    type=click.Choice(STAGES),
    help="A stage to run without a stop. Every stage not named gets one, except"
    " plan, which has no queue stop.",
)
_all_option = click.option("--all", "every", is_flag=True, help="Automate every stage.")


def _selected(automate: tuple[str, ...], *, every: bool) -> list[str]:
    """The chosen stages in pipeline order."""
    return [stage for stage in STAGES if every or stage in automate]


def _require_offered(ticket: str, client: str, cfg: ClientConfig) -> None:
    """Refuse unless the ticket's linked worktree holds a claimed offer."""
    target = _target(ticket, cfg)
    ticket_id = _ticket_id(ticket)
    # git still lists a worktree whose directory was deleted without a prune.
    if target.worktree is None or not target.worktree.is_dir():
        msg = (
            f"there is no linked worktree on {target.branch}, so there is no offered"
            " run: the offer record is kept in that worktree's"
            " .cw/guided-state.json. Start a new guided run with /guided-issue"
            f" {ticket_id}."
        )
        raise CwError(msg)
    if _load_state(target.worktree).offered is None:
        msg = (
            "no automation offer was claimed for this run; run cw guided offer"
            f" {ticket_id} -c {client} first"
        )
        raise CwError(msg)


@guided.command("preview")
@click.argument("ticket")
@_client_option
@_automate_option
@_all_option
@click.option("--keep", is_flag=True, help="Keep the current settings.")
@handle_errors
def guided_preview(
    ticket: str, client: str, automate: tuple[str, ...], every: bool, keep: bool
) -> None:
    """Show the clients.yaml change for a choice of stages to automate.

    It writes nothing.
    """
    if [bool(automate), every, keep].count(True) != 1:
        msg = "pass exactly one of --automate, --all or --keep"
        raise click.UsageError(msg)
    _require_offered(ticket, client, get_client(client))
    header: dict[str, object] = {"ticket": _ticket_id(ticket), "client": client}
    if keep:
        _emit({"status": "dismissed", **header})
        return
    selected = _selected(automate, every=every)
    proposal = propose(client, selected)
    gaps = proposal.unenforceable
    status = "preview" if proposal.changes else "unchanged"
    if gaps:
        status = "unenforceable"
    digest = proposal.digest if status == "preview" else None
    choice = ["--all"] if every else [a for s in selected for a in ("--automate", s)]
    command = ["cw", "guided", "apply", _ticket_id(ticket), "-c", client, *choice]
    _emit(
        {
            "status": status,
            **header,
            "automate": selected,
            "path": str(proposal.path),
            "diff": proposal.diff,
            "digest": digest,
            "apply_command": (
                None if digest is None else shlex.join([*command, "--expect", digest])
            ),
            "changes": _dump(proposal.changes),
            "stops_before": client_stops(proposal.before, proposal.config),
            "stops_after": client_stops(proposal.after, proposal.config),
            "still_stops": proposal.still_stops,
            "unenforceable": gaps,
            "notes": proposal.notes,
        }
    )


@guided.command("apply")
@click.argument("ticket")
@_client_option
@_automate_option
@_all_option
@click.option("--expect", required=True, help="The digest preview printed.")
@handle_errors
def guided_apply(
    ticket: str, client: str, automate: tuple[str, ...], every: bool, expect: str
) -> None:
    """Save the previewed change to clients.yaml.

    A person runs this; it is refused inside a dispatch worker.
    """
    if bool(automate) == every:
        msg = "pass exactly one of --automate or --all"
        raise click.UsageError(msg)
    refuse_inside_dispatch_worker(_APPLY_IN_WORKER)
    _require_offered(ticket, client, get_client(client))
    proposal, record_path = apply(client, _selected(automate, every=every), expect)
    undo_command = shlex.join(
        ["cw", "guided", "undo", _ticket_id(ticket), "-c", client]
    )
    _emit(
        {
            "status": "applied" if proposal.changes else "unchanged",
            "ticket": _ticket_id(ticket),
            "client": client,
            "path": str(proposal.path),
            "changes": _dump(proposal.changes),
            "stops_after": client_stops(proposal.after, proposal.config),
            "still_stops": proposal.still_stops,
            "record_path": None if record_path is None else str(record_path),
            "undo_command": None if record_path is None else undo_command,
            "events_emitted": _record_changes(client, proposal.changes),
        }
    )


# --- undo -------------------------------------------------------------------------


@guided.command("undo")
@click.argument("ticket")
@_client_option
@click.option(
    "--dry-run", is_flag=True, help="Show what would be restored and write nothing."
)
@handle_errors
def guided_undo(ticket: str, client: str, dry_run: bool) -> None:
    """Restore the keys cw guided apply changed, keeping any key edited since.

    A person runs this; it is refused inside a dispatch worker. It covers every
    apply for the client, whichever TICKET is named.
    """
    refuse_inside_dispatch_worker(_UNDO_IN_WORKER)
    undone = undo(client, dry_run=dry_run)
    status = "undone" if undone.changes else "nothing_to_undo"
    _emit(
        {
            "status": "preview" if dry_run else status,
            "ticket": _ticket_id(ticket),
            "client": client,
            "path": str(undone.path),
            "diff": undone.diff,
            "changes": _dump(undone.changes),
            "kept": undone.kept,
            "blocking": undone.blocking,
            "events_emitted": (
                0 if dry_run else _record_changes(client, undone.changes)
            ),
        }
    )


# --- shared -----------------------------------------------------------------------


def _dump(changes: Iterable[Change]) -> list[dict[str, object]]:
    return [change.model_dump() for change in changes]


def _record_changes(client: str, changes: Iterable[Change]) -> int:
    """One ``lane.config_changed`` per changed scope; how many were recorded.

    Every scope is attempted. The settings are already saved, so the failures are
    raised together at the end, each saying that its change was applied.
    """
    scopes: dict[str | None, dict[str, list[object]]] = {}
    for change in changes:
        scopes.setdefault(change.lane, {})[change.key] = [change.before, change.after]
    failures: list[str] = []
    for lane, changed in scopes.items():
        try:
            _emit_lane_config_changed(client, lane, changed)
        except CwError as exc:
            failures.append(str(exc))
    if failures:
        raise CwError("\n".join(failures))
    return len(scopes)
