"""The fix_agent recipe: spawn the auto-dev-review fix loop as a cw session (#2017).

A narrow, single-call-site wrapper around spawn_create_impl, modeled on
address_review.py's _dispatch_address_review -- NOT an RFC-0010 detect/act
recipe (no dev-queue candidate, no dev_queue_lock, no fired_at latch).

Its single caller is ``cw.reconcile.fix_dispatch``'s post-lock dispatch phase,
which runs on a reconcile tick in a process that is never resident in the
ticket's worktree (#2017 R21). It is deliberately NOT called from the REVIEW
session that produced the action list: ``cw.spawn._write_hook_context`` refuses
any DAEMON spawn into a worktree whose ``cw-context.json`` names a still-live
session, and a review session dispatching into its own worktree is exactly that
case. The review session's responsibility ends at recording a
:class:`~cw.models.PendingFixDispatch` on its queue row and exiting.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from cw.events import record_event
from cw.exceptions import (
    BaseMergeConflictError,
    GitTimeoutError,
    HookContextConflictError,
    RemoteRefUnresolvedError,
    WorktreeOccupiedError,
)
from cw.merge_probe import probe_default_merge
from cw.models import (
    HOOK_CONTEXT_RELATIVE_PATH,
    TERMINAL_SESSION_STATUSES,
    OrchestratorEventType,
    SessionPurpose,
    resolve_base_branch,
)
from cw.native_daemon import get_native_daemon_client
from cw.opencode_runner import HOST_KILL_RULE
from cw.worktree import (
    ReuseRefreshOptions,
    ReuseRefreshReport,
    _git_dir,
    _ref_exists,
    _run_git,
    _upstream_ref,
    _warn_fetch_degraded_once,
    create_worktree,
    run_network_git,
    worktree_path_for,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask
    from cw.native_daemon import NativeDaemonClient

_log = logging.getLogger("cw.reconcile.review_recipes")


def _refuse_if_worktree_references_live_session(
    client: ClientConfig, branch: str
) -> None:
    """Raise if the target worktree's hook context names a non-terminal session.

    A read-only pre-check, and a deliberate duplication of
    ``cw.spawn._write_hook_context``'s DAEMON-branch interpretation rather than
    a helper extracted from it: R21.1 forbids editing that guard at all, and
    extraction would edit it. The duplication is safe by construction because
    this is only a fast-fail -- ``spawn_create_impl``'s own unmodified call to
    that guard remains the authoritative enforcement at the end of
    :func:`dispatch_fix_agent`. A divergence between the two can therefore only
    ever produce a slower refusal, never an unsafe spawn.

    Its value is R22: it moves the refusal ahead of the fetch/merge, so a
    dispatch that cannot succeed leaves the worktree byte-identical.
    """
    context_path = worktree_path_for(client, branch) / HOOK_CONTEXT_RELATIVE_PATH
    if not context_path.exists():
        return
    try:
        prior = json.loads(context_path.read_text(encoding="utf-8"))
        prior_session_id: str | None = prior.get("session_id")
    except (OSError, json.JSONDecodeError):
        return
    if prior_session_id is None:
        return
    from cw.session_retention import find_session_by_id

    prior_sess = find_session_by_id(prior_session_id)
    if prior_sess is None or prior_sess.status in TERMINAL_SESSION_STATUSES:
        return
    msg = (
        f"dispatch_fix_agent: {context_path} references live session "
        f"{prior_session_id!r} (status: {prior_sess.status}). Refusing to "
        "dispatch the fix agent into a worktree another session still holds."
    )
    raise HookContextConflictError(msg, conflicting_session_id=prior_session_id)


def _resolve_fix_remote_ref(
    branch: str, remote_branch: str | None, worktree: Path
) -> str | None:
    """Return the first candidate remote ref whose TIP equals *worktree*'s HEAD.

    Three rungs, in priority order: the impl sentinel's reported branch (when
    one was reported), the checked-out branch's configured ``@{u}``, and the
    templated ``origin/<branch>`` guess (#2145's fallback).

    Selection is on tip-equality, not existence (#2209). A candidate that
    resolves but points somewhere other than HEAD is SKIPPED and the ladder
    keeps walking — it neither wins nor raises. That is the whole divergence
    from the removed upstream-first ``_resolve_remote_ref`` helper (deleted
    in #2266), which stopped at the first ref that merely exists and so
    could not express "exists but stale, keep going": under git's default
    ``branch.autoSetupMerge`` a cw dispatch worktree's
    ``@{u}`` is ``origin/<default_branch>``, which always exists and is never
    the fix branch, and treating that as the answer reproduced the exact
    review -> failed dispatch -> review loop #2209 exists to end.

    ``None`` only once no rung's tip matches — the caller turns that into a
    :exc:`RemoteRefUnresolvedError`.
    """
    head_sha = _run_git("rev-parse", "HEAD", cwd=worktree).stdout.strip()
    upstream = _upstream_ref(worktree)
    candidates = [
        f"origin/{remote_branch}" if remote_branch else None,
        upstream,
        f"origin/{branch}",
    ]
    for candidate in candidates:
        if candidate is None or not _ref_exists(candidate, worktree):
            continue
        if _run_git("rev-parse", candidate, cwd=worktree).stdout.strip() == head_sha:
            return candidate
    return None


_FIX_WORKTREE_PREAMBLE = (
    "You are already isolated: cw started this session inside its own git "
    "worktree, `{worktree}`. The background-session instruction to call "
    "`EnterWorktree` before editing does not apply here, even though this path "
    "is not under `.claude/worktrees/`. Edit, commit and push in this directory. "
    "`EnterWorktree` is denied for cw workers; do not call it or create another "
    "worktree."
)


def _fix_worktree_preamble(worktree: Path) -> str:
    """Tell a fix session it already sits in its own worktree (#3957).

    Answers the background-session system instruction directly, because the
    instruction's own exemption (``.claude/worktrees/``) does not cover cw's
    ``~/.cw/wt/`` worktrees. It also carries the host-kill rule (#4062): the
    session is ``headless=False``, so ``cw guard-host-kill`` does not cover it.
    """
    return f"{_FIX_WORKTREE_PREAMBLE.format(worktree=worktree)}\n\n{HOST_KILL_RULE}"


def dispatch_fix_agent(
    *,
    client: ClientConfig,
    branch: str,
    prompt: str,
    label: str,
    ticket_id: str,
    lane: str,
    parent: str,
    remote_branch: str | None = None,
    native_daemon: NativeDaemonClient | None = None,
    task: TicketTask | None = None,
) -> str:
    """Provision the ticket's worktree, refresh it against main, dispatch the fix agent.

    Provisioning reuses ``create_worktree(client, branch)`` -- the same
    branch-keyed helper ``dispatch/claim.py`` calls, resolving to the same
    per-ticket worktree path every pipeline stage reuses
    (``allow_dirty_reuse=True``). Since the async redesign the review stage no
    longer removes that worktree, so this call almost always hits
    ``create_worktree``'s idempotent-reuse branch rather than provisioning
    anything.

    Order is load-bearing (R22): the live-session pre-check is a pure read that
    runs before anything touches the worktree. ``create_worktree`` is then
    called with ``refresh=ReuseRefreshOptions(...)`` (#2213, #2238): a network
    ``git fetch`` of ``origin/<branch>`` (can be slow; a failed fetch skips
    the fast-forward and uses the worktree as-is), then a fast-forward of the
    reused worktree to it -- only when the worktree is unoccupied (no unsaved
    work, no live session in cw state or worker in the daemon roster homed on
    it, occupancy re-checked immediately before the merge), clean, on the
    expected branch and strictly behind; otherwise it is left exactly as it
    is. Never a reset. A fast-forward that moves HEAD records one
    ``worktree.fast_forwarded`` audit event carrying *ticket_id* (see
    ``docs/events.md``).

    **"The refresh did not move the worktree" means two different things, and
    only one of them stops this dispatch.**

    - *Occupied -- abort.* A live cw session, a live daemon-roster worker, or an
      indeterminate read of either (fail closed) means another worker may be
      operating in the tree. ``create_worktree`` RAISES
      :exc:`~cw.exceptions.WorktreeOccupiedError` for it, and this function
      converts that straight away into the existing transient
      :exc:`HookContextConflictError`, before any later step can act on the
      worktree: the HEAD verification, ``git fetch``, the merge of
      ``origin/<default_branch>`` into it, the hook-context write and the spawn.
      Refusing only the fast-forward and then merging into and spawning onto a
      tree a live worker is using would defeat the guard's whole purpose. The
      conflict is the transient one (retried next tick, escalated by
      ``cw.reconcile.fix_dispatch`` once it stops being transient), so nothing
      is lost by skipping.
    - *Not refreshed -- proceed.* Unsaved work (this path legitimately reuses a
      worktree carrying a prior stage's churn), a failed fetch, a diverged
      branch, a fast-forward git refused, an OS error or a branch absent from
      origin all leave the tree the caller's to use as it is. The dispatch goes
      on, and each failure is named in a friction note (below).

    Past the occupancy refusal the HEAD verification runs, before
    ``fetch``/``merge``, the only other mutating steps. A precondition failure
    therefore leaves the worktree untouched except for the fast-forward, which
    strictly advances HEAD and needs no compensating restore. Unlike
    ``create_worktree``, this caller has a friction surface (the prompt prefix),
    so each refresh failure -- fetch failed (with git's reason), fast-forward
    refused, diverged, an OS error -- reported through the report's ``notes`` is
    named there, worktree and reason, alongside the log line.

    The HEAD verification IS the ref resolution since #2209:
    :func:`_resolve_fix_remote_ref` walks a three-rung ladder -- the impl
    sentinel's *remote_branch*, then the branch's ``@{u}`` (#2145), then the
    templated ``origin/<branch>`` guess -- and returns the first candidate
    whose TIP equals this worktree's HEAD, skipping any that resolve but are
    stale. Nothing matching raises :exc:`RemoteRefUnresolvedError`, which the
    caller parks on rather than retrying. ``remote_branch`` is the branch the
    impl session's sentinel reported having pushed, which need not be the
    templated name; ``branch`` stays the local/worktree key either way, because
    every other pipeline stage provisions this ticket's worktree under it.
    (This replaces an agent eyeballing ``git log --oneline -1``.) After the
    fetch, :func:`cw.merge_probe.probe_default_merge` asks whether merging
    ``origin/<default_branch>`` would conflict (#2979). A branch that is merely
    behind, or whose merge would be clean, is NOT merged: a clean merge needs
    no fix agent and never causes a review, and GitHub merges a clean branch
    itself. A conflict raises :exc:`BaseMergeConflictError` naming the
    conflicting files, with nothing merged and the worktree untouched --
    never force, never
    auto-resolve. A probe that cannot tell (``unavailable``) adds a friction
    note and spawns with the branch left as is.

    ``prompt`` is the action-list TEXT, carried here from the queue row's
    :class:`~cw.models.PendingFixDispatch`. It is deliberately not a path: the
    worktree that would hold such a file is not a durable surface (R21.4).

    ``headless`` is deliberately NOT a parameter: this dispatch is always
    ``headless=False``. A headless session that never emits ``AUTO_DEV_RESULT``
    (the fix agent never does) defers forever in the Stop hook since ADR-0014
    (``_handle_headless_no_sentinel``).

    The spawn passes NO ``task=`` kwarg to ``spawn_create_impl`` (mirrors
    address_review's "Resolution 6: no dev-queue correlation") --
    ``task.attempts`` and lane occupancy are untouched. *task* here is the
    queue row, read only for its merge base (``resolve_base_branch``, #3780):
    the worktree is created, and the merge probe and its notes run, against
    ``origin/<base>``. ``None`` or a null base is ``client.default_branch``.

    Unlike ``_dispatch_address_review``, does NOT catch ``CwError``: the caller
    (``cw.reconcile.fix_dispatch``) distinguishes a transient
    :exc:`HookContextConflictError` (retry next tick) from a hard failure
    (clear the latch and escalate), and can only do so if both reach it.

    ``native_daemon`` (#2213 round 7) is this dispatch's own
    :class:`~cw.native_daemon.NativeDaemonClient`, threaded into
    ``create_worktree``'s occupancy check instead of that check defaulting to
    :func:`~cw.native_daemon.get_native_daemon_client` several calls down.
    This function is the entry point (``cw.reconcile.fix_dispatch`` has none in
    scope today), so it defaults to the real client when omitted -- the same
    shape as :func:`cw.native_daemon.get_native_daemon_client` -- and tests inject
    :class:`~cw.native_daemon.FakeNativeDaemonClient` here directly.

    ``parent`` is resolved via :func:`cw.session_retention.find_session_by_id`
    (cw id, ``claude_session_id``, or an archived session -- #2149) rather
    than passed straight through to ``spawn_create_impl``. When it cannot be
    resolved at all, this is NOT treated as a hard failure: a friction note is
    prepended to *prompt* and a warning is logged, but the fix agent still
    spawns with ``parent=None``. Losing parent lineage is strictly better than
    losing the fix-loop handoff outright -- the caller's broad ``except
    CwError`` would otherwise clear the latch and page the operator for a
    problem the fix agent itself doesn't need the parent link to solve.
    """
    from cw.session_retention import find_session_by_id

    resolved_parent = find_session_by_id(parent)
    effective_parent: str | None = None
    effective_prompt = prompt
    if resolved_parent is not None:
        effective_parent = resolved_parent.id
    else:
        effective_prompt = (
            f"_Friction note: parent session {parent!r} could not be resolved "
            "(checked hot and archived state) -- this fix agent has no "
            "recorded parent session lineage._\n\n"
        ) + prompt
        _log.warning(
            "dispatch_fix_agent: could not resolve parent %r (checked hot and "
            "archived state); spawning with parent=None",
            parent,
        )

    daemon = native_daemon or get_native_daemon_client()
    _refuse_if_worktree_references_live_session(client, branch)
    report = ReuseRefreshReport()
    try:
        worktree = create_worktree(
            client,
            branch,
            allow_dirty_reuse=True,
            refresh=ReuseRefreshOptions(
                report=report, ticket_id=ticket_id, native_daemon=daemon
            ),
            task=task,
        )
    except WorktreeOccupiedError as exc:
        # A live session or worker may be homed on this worktree. The steps
        # below touch it (fetch, merge probe, hook-context write, spawn), so none
        # may run: skip the whole dispatch and let the caller's
        # transient-conflict handling retry. HEAD may already have moved if
        # create_worktree's fast-forward (and, #2233, its post-ff submodule
        # sync) landed before the occupancy re-check raised this -- that
        # move is never undone, but nothing further is spawned, dispatched,
        # or removed.
        msg = (
            f"dispatch_fix_agent: worktree {exc.path} for {branch} may be held "
            f"by a live session or daemon worker ({exc.reason}). "
            "Refusing to fetch, probe or dispatch the fix agent into it; HEAD "
            "may already have moved if a fast-forward landed before the "
            "occupant was found, but nothing further was spawned or "
            "dispatched into it."
        )
        raise HookContextConflictError(msg) from exc
    effective_prompt = (
        "".join(f"_Friction note: {note}_\n\n" for note in report.notes)
        + effective_prompt
    )

    if _resolve_fix_remote_ref(branch, remote_branch, worktree) is None:
        upstream = _upstream_ref(worktree)
        reported_clause = (
            f"reported remote branch origin/{remote_branch} does not resolve; "
            if remote_branch
            else ""
        )
        msg = (
            f"dispatch_fix_agent: cannot determine remote ref for {branch} "
            f"-- {reported_clause}configured upstream is {upstream!r} and it "
            f"does not resolve, and origin/{branch} does not resolve either."
            if upstream is not None
            else f"dispatch_fix_agent: cannot determine remote ref for "
            f"{branch} -- {reported_clause}no upstream configured, and "
            f"origin/{branch} does not resolve either."
        )
        raise RemoteRefUnresolvedError(msg)

    notes = [
        _fetch_origin_bounded(client, task=task),
        _probe_default_merge(client, branch, worktree, task=task),
    ]
    present = [note for note in notes if note is not None]
    if present:
        effective_prompt = f"_Friction note: {' '.join(present)}_\n\n{effective_prompt}"
    # Outermost, so the prompt still ends with the Health Check block (#3957).
    effective_prompt = f"{_fix_worktree_preamble(worktree)}\n\n{effective_prompt}"

    # Function-local import breaks the cw.spawn <-> cw.reconcile cycle
    # (address_review.py does the identical thing for the same reason).
    from cw.spawn import spawn_create_impl

    session_id = spawn_create_impl(
        client=client,
        worktree=worktree,
        prompt=effective_prompt,
        label=label,
        headless=False,
        ticket_id=ticket_id,
        lane=lane,
        parent=effective_parent,
        purpose=SessionPurpose.FIX,
        base_branch=resolve_base_branch(client, task),
    )
    # R24 MUST_FIX: mirrors dispatch/claim.py's own post-spawn emission, so a
    # fix session is as auditable as any other dispatched session. "client" is
    # the client NAME, not the ClientConfig -- every other event payload's
    # "client" key is a plain string, and the object would not serialize.
    record_event(
        OrchestratorEventType.SESSION_SPAWNED,
        {
            "ticket_id": ticket_id,
            "client": client.name,
            "session_id": session_id,
            "lane": lane,
        },
        correlation_id=ticket_id,
    )
    return session_id


def _fetch_origin_bounded(
    client: ClientConfig, *, task: TicketTask | None = None
) -> str | None:
    """``git fetch origin`` under the tick's fetch gate; a friction note if it degraded.

    Inside a dispatch tick the fetch is bounded (#2910). An expiry or a gate
    skip is logged once per distinct failure (the tick's dedup set) and returned
    as a note, and the caller probes against the tracking ref it already has.
    It is never raised: ``HookContextConflictError`` escalates by age to
    ``_stamp_dispatch_failure``, and so does a generic ``CwError``, and an
    expiry must not revert the row (ADR-0014). Any other fetch failure
    propagates as before.
    """
    git_dir = _git_dir(client)
    try:
        run_network_git(client.name, "fetch", "origin", cwd=git_dir)
    except GitTimeoutError as exc:
        reason = _warn_fetch_degraded_once(client.name, git_dir, exc)
        base = resolve_base_branch(client, task)
        return (
            f"fetch of origin did not complete ({reason}); the conflict check "
            f"against origin/{base} used the possibly stale "
            "local tracking ref"
        )
    return None


def _probe_default_merge(
    client: ClientConfig,
    branch: str,
    worktree: Path,
    *,
    task: TicketTask | None = None,
) -> str | None:
    """Raise on a conflicting base-branch merge; a friction note if unknown (#2979).

    The base is the row's merge target (``resolve_base_branch``, #3780).

    Nothing is merged either way: ``up_to_date`` and ``clean`` return
    ``None``; ``conflict`` raises :exc:`BaseMergeConflictError` naming the
    conflicted files; ``unavailable`` returns the note the caller prepends to
    the prompt.
    """
    base = resolve_base_branch(client, task)
    probe = probe_default_merge(worktree, base)
    if probe.state == "conflict":
        files = "\n".join(probe.conflicted_files) or "(none reported)"
        msg = (
            f"dispatch_fix_agent: merging origin/{base} into "
            f"{branch} would conflict; nothing was merged and the worktree is "
            f"untouched. Conflicting files:\n{files}"
        )
        raise BaseMergeConflictError(msg)
    if probe.state == "unavailable":
        return (
            f"could not check whether origin/{base} conflicts "
            f"with {branch} ({probe.detail}); no merge was attempted and the "
            "branch was left as is"
        )
    return None
