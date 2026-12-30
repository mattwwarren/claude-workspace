"""The ``cw guided`` command group: resume and dedupe for a guided single issue.

The ``/guided-issue`` skill walks one ticket through the five phases in the
person's own session, with no dev-queue row. These commands make the decisions
that must not be left to prose: where a stopped run resumes, and whether a push
or a comment already happened.

- ``status`` reads git, the ``.cw/`` files and the branch's pull request, and
  names the next phase. It writes nothing.
- ``switch-check`` says whether the current directory can take the ticket
  branch with ``git switch``, or why not. It writes nothing.
- ``record`` stores a finished phase's commit in ``.cw/guided-state.json``.
- ``push`` pushes the ticket branch unless origin already has HEAD.
- ``comment`` posts a tracker comment unless an agent-authored one matches.
- ``offer``, ``preview``, ``apply`` and ``undo`` (:mod:`cw.cli.guided_offer`)
  offer to automate stages after a complete run (#4424).

Each prints one JSON object. A failed ``git`` or ``gh`` read exits non-zero
before anything is written remotely. Only offer's claim writes state beyond
record; apply and undo record ``lane.config_changed``, and no other command
records an event.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, cast

import click
from pydantic import BaseModel, ConfigDict, ValidationError

from cw._flock import acquire_flock
from cw._git import (
    LOCAL_GIT_TIMEOUT_SECONDS,
    is_ancestor,
    run_git,
    run_git_unbounded,
)
from cw._lock_guard import LockRank
from cw.atomic import atomic_write_text
from cw.cli._base import handle_errors, main
from cw.config import _guarded_state_lock, get_client
from cw.dev_queue.lifecycle import _tracker_allows_github_fetch
from cw.exceptions import CwError
from cw.gh import (
    fetch_branch_prs,
    fetch_pr_head,
    is_agent_authored,
    read_required_checks,
)
from cw.models.branch import resolve_base_branch, resolve_feature_branch
from cw.plan_fingerprint import PLAN_DRAFT_RELATIVE_PATH
from cw.redact_post_text import git_toplevel, redaction_anchors, resolve_home
from cw.review_adjudication import DEFERRED_FINDINGS_RELATIVE_PATH
from cw.stage_verification.impl_resume import IMPL_COMPLETE_STAGE
from cw.tracker_post import (
    PostStatus,
    fetch_thread,
    plan_parts,
    post_parts,
    readback_matches,
    strip_trailing_marker,
)
from cw.worktree import _git_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from cw.gh import BranchPr, PrHead, RequiredCheck
    from cw.models import ClientConfig

__all__ = ["NEXT_VALUES", "GuidedState", "guided"]

_CW_DIR = ".cw"
_STATE_FILE = "guided-state.json"
_STATE_LOCK_FILE = "guided-state.lock"
_PLAN_FILE = "plan.md"
_ORIGIN = "origin/"
_WORKTREE_LINE = "worktree "
_BRANCH_LINE = "branch refs/heads/"
_ISSUE_NUMBER = re.compile(r"\d+")
_TRAILER_FORMAT = "--format=%(trailers:key=Auto-Dev-Stage,valueonly)"
_PR_OPEN = "OPEN"

#: ``.cw/`` files a later run in the same directory would pick up as its own.
_CARRIED_FILES = (
    _STATE_FILE,
    _PLAN_FILE,
    PLAN_DRAFT_RELATIVE_PATH.name,
    DEFERRED_FINDINGS_RELATIVE_PATH.name,
)
_NAMED_CHANGES = 5

_FINALIZE = "finalize"
_PHASES = ("intake", "plan", "implement", "review", _FINALIZE)
_PUSHED_PHASES = frozenset({"implement", "review", _FINALIZE})
_KIND_BODY = "body"
_KIND_PR_LINK = "pr-link"

#: Every value ``status`` can report as ``next``.
NEXT_VALUES: Final = (
    "worktree",
    "stop",
    "finalize_open_pr",
    "finalize",
    "local_result",
    "review",
    "implement",
    "plan",
    "intake",
)

type _Result = Literal["pr", "local"]


class GuidedState(BaseModel):
    """``.cw/guided-state.json``: each finished phase's commit, and the result.

    ``offered`` is when the run's one automation offer was claimed.
    """

    model_config = ConfigDict(extra="forbid")

    intake: str | None = None
    plan: str | None = None
    implement: str | None = None
    review: str | None = None
    finalize: str | None = None
    result: _Result | None = None
    offered: str | None = None


class _Target(NamedTuple):
    """The ticket's client repository, branch and linked worktree, if any."""

    repo: Path
    branch: str
    worktree: Path | None
    cfg: ClientConfig


class _Checkout(NamedTuple):
    """One ``git worktree list`` entry; no branch means a detached HEAD."""

    path: Path
    branch: str | None


class _Tips(NamedTuple):
    """What the local refs say about the ticket branch."""

    base: str
    local: str | None
    origin: str | None

    @property
    def base_ref(self) -> str:
        return f"{_ORIGIN}{self.base}"

    @property
    def pushed(self) -> bool:
        return self.local is not None and self.local == self.origin


def _git(cwd: Path, *args: str, ok: tuple[int, ...] = (0,)) -> str:
    """Stripped stdout of ``git <args>`` in *cwd*; ``CwError`` on any failure."""
    try:
        done = run_git(
            args, cwd=cwd, capture_output=True, timeout=LOCAL_GIT_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        msg = f"git {args[0]} could not run: {type(exc).__name__}"
        raise CwError(msg) from exc
    if done.returncode not in ok:
        msg = f"git {args[0]} failed (exit {done.returncode}): {done.stderr.strip()}"
        raise CwError(msg)
    return done.stdout.strip()


def _ticket_id(ticket: str) -> str:
    return ticket.removeprefix("#")


def _worktrees(repo: Path) -> list[_Checkout]:
    """Every checkout of *repo*, the main checkout first."""
    checkouts: list[_Checkout] = []
    for block in _git(repo, "worktree", "list", "--porcelain").split("\n\n"):
        lines = block.splitlines()
        branch = next(
            (
                line.removeprefix(_BRANCH_LINE)
                for line in lines
                if line.startswith(_BRANCH_LINE)
            ),
            None,
        )
        checkouts.append(_Checkout(Path(lines[0].removeprefix(_WORKTREE_LINE)), branch))
    return checkouts


def _linked_worktree(repo: Path, branch: str) -> Path | None:
    """The linked worktree on *branch*; the main checkout, listed first, never."""
    return next((c.path for c in _worktrees(repo)[1:] if c.branch == branch), None)


def _target(ticket: str, cfg: ClientConfig) -> _Target:
    repo = _git_dir(cfg)
    branch = resolve_feature_branch(_ticket_id(ticket), cfg)
    return _Target(repo, branch, _linked_worktree(repo, branch), cfg)


def _own_worktree(target: _Target) -> Path:
    """The ticket's worktree, refused unless this command runs inside it."""
    toplevel = git_toplevel()
    worktree = target.worktree
    if (
        worktree is None
        or toplevel is None
        or Path(toplevel).resolve() != worktree.resolve()
    ):
        msg = f"run this from the worktree on {target.branch}"
        raise CwError(msg)
    return worktree


def _default_branch(repo: Path, cfg: ClientConfig | None) -> str:
    """``origin/HEAD``'s branch, else the client's declared ``default_branch``."""
    ref = _git(
        repo,
        "symbolic-ref",
        "--quiet",
        "--short",
        "refs/remotes/origin/HEAD",
        ok=(0, 1),
    )
    if ref:
        return ref.removeprefix(_ORIGIN)
    # The model's own "main" is a guess the person never made, so an omitted
    # key does not count.
    if cfg is not None and "default_branch" in cfg.model_fields_set:
        declared = resolve_base_branch(cfg)
        if _ref_sha(repo, f"refs/remotes/{_ORIGIN}{declared}"):
            return declared
    msg = (
        "origin/HEAD is not set, so the base branch is unknown; run"
        " `git remote set-head origin --auto`"
    )
    raise CwError(msg)


def _ref_sha(repo: Path, ref: str) -> str | None:
    """The commit *ref* names, or None when it does not exist."""
    return _git(repo, "rev-parse", "--verify", "--quiet", ref, ok=(0, 1)) or None


def _tips(target: _Target) -> _Tips:
    repo, branch, _, cfg = target
    return _Tips(
        base=_default_branch(repo, cfg),
        local=_ref_sha(repo, f"refs/heads/{branch}"),
        origin=_ref_sha(repo, f"refs/remotes/{_ORIGIN}{branch}"),
    )


def _state_path(worktree: Path) -> Path:
    return worktree / _CW_DIR / _STATE_FILE


@contextlib.contextmanager
def _state_lock(worktree: Path) -> Iterator[None]:
    """Hold this across every load, change and save of the guided state."""
    path = worktree / _CW_DIR / _STATE_LOCK_FILE
    try:
        path.parent.mkdir(exist_ok=True)
    except OSError as exc:
        msg = f"could not create {path.parent}: {exc.strerror}"
        raise CwError(msg) from exc
    with _guarded_state_lock(
        "guided_state",
        path,
        LockRank.STATE,
        lambda fd: acquire_flock(fd, path, lock_name="guided_state", bounded=False),
    ):
        yield


def _load_state(worktree: Path) -> GuidedState:
    """The recorded phases; an absent file is an empty state, a bad one an error."""
    path = _state_path(worktree)
    try:
        return GuidedState.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return GuidedState()
    except (OSError, ValidationError) as exc:
        msg = f"could not read {path}: {type(exc).__name__}; fix or delete it"
        raise CwError(msg) from exc


def _save_state(worktree: Path, state: GuidedState) -> None:
    path = _state_path(worktree)
    try:
        path.parent.mkdir(exist_ok=True)
        atomic_write_text(path, state.model_dump_json(indent=2) + "\n")
    except OSError as exc:
        msg = f"could not write {path}: {exc.strerror}"
        raise CwError(msg) from exc


def _count(repo: Path, start: str, end: str) -> int:
    return int(_git(repo, "rev-list", "--count", f"{start}..{end}"))


def _recorded_reaches(target: _Target, sha: str, tip: str) -> bool:
    """Whether a recorded commit is still in the branch's history."""
    reaches = is_ancestor(target.repo, sha, tip)
    if reaches is None:
        msg = f"{_STATE_FILE} names commit {sha}, which git cannot compare with {tip}"
        raise CwError(msg)
    return reaches


def _find_pr(target: _Target) -> tuple[BranchPr, PrHead] | None:
    """The branch's PR, an OPEN one first; ``CwError`` when gh cannot say."""
    prs, _available = fetch_branch_prs(target.branch, cwd=target.repo)
    if prs is None:
        msg = f"could not list pull requests for {target.branch} with gh"
        raise CwError(msg)
    if not prs:
        return None
    pr = next((pr for pr in prs if pr.state == _PR_OPEN), prs[0])
    head = fetch_pr_head(pr.url, cwd=target.repo)
    if head is None:
        msg = f"could not read the head of {pr.url} with gh"
        raise CwError(msg)
    return pr, head


def _branch_pr(target: _Target) -> dict[str, object] | None:
    """:func:`_find_pr` as ``status`` prints it."""
    found = _find_pr(target)
    if found is None:
        return None
    pr, head = found
    return {"number": pr.number, "url": pr.url, "state": pr.state, "head": head.oid}


def _require_green_checks(repo: Path, url: str, *, retry: str) -> None:
    """Refuse unless every required check of *url* has finished green (#4424).

    *retry* is what the person runs once pending checks have finished.
    """
    read = read_required_checks(url, cwd=repo)
    if read.none_reported:
        msg = (
            f"no required checks were reported for the PR head of {url}, so cw cannot"
            " tell whether the run was clean; a repository without CI gets no"
            " automation offer after a pull request run"
        )
        raise CwError(msg)
    if read.failing is None or read.pending is None or read.cancelled is None:
        msg = f"could not read the required checks of {url} with gh"
        raise CwError(msg)
    sentences = [
        f"required checks {state} on {url}: {_names(checks)}"
        for state, checks in (
            ("are failing", read.failing),
            ("were cancelled", read.cancelled),
            ("are still pending", read.pending),
        )
        if checks
    ]
    if read.pending:
        sentences.append(f"The offer is not used up: {retry}")
    if sentences:
        raise CwError(". ".join(sentences))


def _names(checks: Sequence[RequiredCheck]) -> str:
    return ", ".join(check.name for check in checks)


def _completed_pr(
    target: _Target, tips: _Tips, *, recorded: str | None, closed: str, retry: str
) -> BranchPr:
    """The run's PR, refused unless it is open, unarmed, at the tip and green.

    ``offer`` passes the *recorded* finalize commit, which the PR must also be
    at; ``record`` passes None. *closed* says what a finished PR rules out.
    """
    found = _find_pr(target)
    if found is None:
        msg = f"there is no pull request for {target.branch}"
        raise CwError(msg)
    pr, head = found
    if head.state != _PR_OPEN:
        msg = f"{pr.url} is {head.state.lower()}; only an open pull request {closed}"
        raise CwError(msg)
    if head.oid != tips.local or recorded not in (None, head.oid):
        wanted = (
            f"the local tip {tips.local}"
            if recorded is None
            else f"the recorded finalize commit {recorded} at the local tip"
        )
        msg = f"{pr.url} is at {head.oid}, not {wanted}"
        raise CwError(msg)
    if head.auto_merge_armed:
        msg = f"auto-merge is armed on {pr.url}"
        raise CwError(msg)
    _require_green_checks(target.repo, pr.url, retry=retry)
    return pr


def _cw_files(worktree: Path | None) -> list[str]:
    if worktree is None or not (worktree / _CW_DIR).is_dir():
        return []
    return sorted(
        path.name
        for path in (worktree / _CW_DIR).iterdir()
        if path.is_file() and path.name != _STATE_LOCK_FILE
    )


def _has_impl_trailer(repo: Path, tips: _Tips) -> bool:
    """Whether ANY branch commit carries the trailer: a later fix must not hide it."""
    log = _git(repo, "log", _TRAILER_FORMAT, f"{tips.base_ref}..{tips.local}")
    return IMPL_COMPLETE_STAGE in log.splitlines()


def _next_phase(
    target: _Target,
    tips: _Tips,
    state: GuidedState,
    pr: dict[str, object] | None,
    files: list[str],
) -> str:
    """The first matching resume point."""
    implemented = (
        state.implement is not None
        and tips.local is not None
        and _recorded_reaches(target, state.implement, tips.local)
    )
    reviewed = tips.pushed and state.review == tips.local
    rules = (
        (target.worktree is None, "worktree"),
        (pr is not None and pr["state"] != _PR_OPEN, "stop"),
        (pr is not None, "finalize_open_pr"),
        (reviewed and state.result == "local", "local_result"),
        (reviewed, "finalize"),
        (implemented, "review"),
        (state.plan is not None and _PLAN_FILE in files, "implement"),
        (state.intake is not None, "plan"),
    )
    return next((name for matched, name in rules if matched), "intake")


def _status(target: _Target, *, read_pr: bool) -> dict[str, object]:
    repo, branch, worktree, _ = target
    tips = _tips(target)
    state = GuidedState() if worktree is None else _load_state(worktree)
    files = _cw_files(worktree)
    pr = _branch_pr(target) if read_pr else None
    unpushed = unreviewed = 0
    trailer = False
    if tips.local is not None:
        unpushed = _count(repo, tips.origin or tips.base_ref, tips.local)
        unreviewed = _count(repo, state.review or tips.base_ref, tips.local)
        trailer = _has_impl_trailer(repo, tips)
    return {
        "branch": branch,
        "base": tips.base,
        "local_tip": tips.local,
        "origin_tip": tips.origin,
        "unpushed": unpushed,
        "impl_trailer": trailer,
        "pr": pr,
        "cw_files": files,
        "recorded": state.model_dump(include=set(_PHASES)),
        "result": state.result,
        "unreviewed_commits": unreviewed,
        "next": _next_phase(target, tips, state, pr, files),
    }


def _emit(payload: dict[str, object]) -> None:
    click.echo(json.dumps(payload, indent=2))


def _switch_refusals(
    toplevel: Path, base: str, *, in_main: bool, held: str | None
) -> list[str]:
    """Every reason *toplevel* must not change branch; *held* is one of them."""
    reasons = ["this directory is the main checkout"] if in_main else []
    changes = _git(
        toplevel,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--",
        ".",
        f":(exclude){_CW_DIR}",
    ).splitlines()
    if changes:
        # Split, not sliced: _git strips the first line's leading status column.
        names = ", ".join(
            line.split(maxsplit=1)[1] for line in changes[:_NAMED_CHANGES]
        )
        reasons.append(f"{len(changes)} uncommitted file(s): {names}")
    ahead = _count(toplevel, f"{_ORIGIN}{base}", "HEAD")
    if ahead:
        reasons.append(f"HEAD has {ahead} commit(s) that {_ORIGIN}{base} does not have")
    if held is not None:
        reasons.append(held)
    carried = [name for name in _cw_files(toplevel) if name in _CARRIED_FILES]
    if carried:
        reasons.append(
            f"{_CW_DIR}/ holds files from an earlier run: {', '.join(carried)}"
        )
    return reasons


def _switch_check(ticket: str, cfg: ClientConfig | None) -> dict[str, object]:
    """Whether the current directory can be switched to TICKET's branch."""
    found = git_toplevel()
    if found is None:
        msg = "run this inside a git worktree"
        raise CwError(msg)
    toplevel = Path(found).resolve()
    repo = _git_dir(cfg) if cfg else toplevel
    checkouts = _worktrees(repo)
    paths = [checkout.path.resolve() for checkout in checkouts]
    if toplevel not in paths:
        # An error, not a refusal: a new worktree would be in the wrong repository.
        msg = f"{toplevel} is not a checkout of the client's repository {repo}"
        raise CwError(msg)
    here = paths.index(toplevel)
    branch = resolve_feature_branch(_ticket_id(ticket), cfg)
    base = _default_branch(repo, cfg)
    holder: Path | None = None
    held: str | None = None
    for index, checkout in enumerate(checkouts):
        # The main checkout counts even when this is it: the run never uses it.
        if checkout.branch == branch and (index == 0 or index != here):
            holder = paths[index]
            held = (
                f"the main checkout holds {branch}: {holder}"
                if index == 0
                else f"{branch} is checked out in the worktree {holder}"
            )
    reasons = _switch_refusals(toplevel, base, in_main=here == 0, held=held)
    refs = (f"refs/heads/{branch}", f"refs/remotes/{_ORIGIN}{branch}")
    return {
        "worktree": str(toplevel),
        "current": checkouts[here].branch,
        "branch": branch,
        "base": base,
        "branch_exists": any(_ref_sha(repo, ref) is not None for ref in refs),
        "holder": None if holder is None else str(holder),
        "allowed": not reasons,
        "reasons": reasons,
    }


_client_option = click.option(
    "--client",
    "-c",
    required=True,
    help="Client registered for the ticket's repository.",
)


@main.group("guided")
def guided() -> None:
    """Resume and dedupe helpers for the /guided-issue skill."""


@guided.command("status")
@click.argument("ticket")
@_client_option
@click.option(
    "--no-pr",
    is_flag=True,
    help="Do not look for a pull request (for an origin that is not on GitHub).",
)
@handle_errors
def guided_status(ticket: str, client: str, no_pr: bool) -> None:
    """Report where TICKET's guided run stands and what comes next.

    Reads only. Run `git fetch origin` first: it compares local refs.
    """
    _emit(_status(_target(ticket, get_client(client)), read_pr=not no_pr))


@guided.command("switch-check")
@click.argument("ticket")
@click.option(
    "--client",
    "-c",
    default=None,
    help="Client registered for the ticket's repository, when there is one.",
)
@handle_errors
def guided_switch_check(ticket: str, client: str | None) -> None:
    """Report whether this directory can be switched to TICKET's branch.

    Reads only, and exits 0 when it refuses. Run `git fetch origin` first.
    """
    _emit(_switch_check(ticket, get_client(client) if client else None))


@guided.command("record")
@click.argument("ticket")
@_client_option
@click.option(
    "--phase", required=True, type=click.Choice(_PHASES), help="The finished phase."
)
@click.option(
    "--result",
    type=click.Choice(["pr", "local"]),
    default=None,
    help="With --phase intake: end in a pull request or in a local result.",
)
@handle_errors
def guided_record(ticket: str, client: str, phase: str, result: str | None) -> None:
    """Record a finished phase of TICKET at the current commit.

    Run it from the ticket's worktree. The implement and review phases are
    refused until the commit is on origin. The finalize phase is refused unless
    the pull request is open, unarmed, at this commit, with its required checks
    readable and none failing, pending or cancelled.
    """
    if (phase == "intake") != (result is not None):
        msg = "--result is required with --phase intake, and only there"
        raise click.UsageError(msg)
    target = _target(ticket, get_client(client))
    worktree = _own_worktree(target)
    tips = _tips(target)
    if phase == _FINALIZE:
        # Before the pushed-tip check: a merged PR's branch may be gone.
        _require_complete_pr_run(ticket, client, target, tips, _load_state(worktree))
    if phase in _PUSHED_PHASES and not tips.pushed:
        msg = (
            f"{target.branch} differs from origin, so {phase} is not recorded;"
            " run `cw guided push` first"
        )
        raise CwError(msg)
    update: dict[str, str | None] = {phase: tips.local}
    if result is not None:
        update["result"] = result
    with _state_lock(worktree):
        _save_state(worktree, _load_state(worktree).model_copy(update=update))
    _emit({"phase": phase, "sha": tips.local})


def _require_complete_pr_run(
    ticket: str, client: str, target: _Target, tips: _Tips, state: GuidedState
) -> None:
    """Refuse a finalize record unless the run ended in a clean, open PR."""
    if state.result != "pr":
        msg = "finalize is recorded only for a run that ends in a pull request"
        raise CwError(msg)
    args = f"{_ticket_id(ticket)} -c {client}"
    _completed_pr(
        target,
        tips,
        recorded=None,
        closed="completes a run, so there is no automation offer",
        retry=(
            "once every required check has finished green, run cw guided record"
            f" {args} --phase finalize, then cw guided offer {args} again."
        ),
    )


def _refresh_origin_tip(worktree: Path, branch: str) -> str | None:
    """Origin's current tip of *branch*, fetched, or None when it has none."""
    ref = f"refs/heads/{branch}"
    if not _git(worktree, "ls-remote", "origin", ref):
        return None
    tracking = f"refs/remotes/{_ORIGIN}{branch}"
    _git(worktree, "fetch", "origin", f"+{ref}:{tracking}")
    return _ref_sha(worktree, tracking)


@guided.command("push")
@click.argument("ticket")
@_client_option
@handle_errors
def guided_push(ticket: str, client: str) -> None:
    """Push TICKET's branch to origin, unless origin already has this commit.

    Run it from the ticket's worktree. The push is plain, never forced.
    """
    target = _target(ticket, get_client(client))
    worktree = _own_worktree(target)
    head = _git(worktree, "rev-parse", "HEAD")
    skipped = _refresh_origin_tip(worktree, target.branch) == head
    if not skipped:
        # The destination is explicit: with push.default=upstream a bare branch
        # name follows the upstream, which may be the default branch.
        refspec = f"HEAD:refs/heads/{target.branch}"
        # Unbounded: the push runs the repository's own pre-push hooks.
        done = run_git_unbounded(["push", "-u", "origin", refspec], cwd=worktree)
        if done.returncode != 0:
            msg = f"git push failed (exit {done.returncode}): {done.stderr.strip()}"
            raise CwError(msg)
    _emit({"pushed": not skipped, "skipped": skipped, "sha": head})


def _read_text(path: Path, what: str) -> str:
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"could not read the {what} {path}: {type(exc).__name__}"
        raise CwError(msg) from exc
    if not text.strip():
        msg = f"the {what} {path} is empty"
        raise CwError(msg)
    return text


def _load_comments(path: Path) -> list[dict[str, object]]:
    """The comments a session fetched itself: a JSON list of ``{body, url}``."""
    text = _read_text(path, "comments file")
    try:
        data: object = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, list) or not all(
        isinstance(item, dict) and isinstance(item.get("body"), str) for item in data
    ):
        msg = f"{path} must be a JSON list of objects with a string `body`"
        raise CwError(msg)
    return cast("list[dict[str, object]]", data)


def _find_comment(
    comments: Sequence[dict[str, object]], matches: Callable[[str], bool]
) -> dict[str, object] | None:
    """The first agent-authored comment whose text *matches*."""
    for comment in comments:
        body = str(comment.get("body"))
        if is_agent_authored(body) and matches(body):
            return comment
    return None


def _same_text(part: str) -> Callable[[str], bool]:
    """A matcher for a posted comment that is *part* plus the agent marker."""
    return lambda body: readback_matches(part, strip_trailing_marker(body))


def _comment_parts(text: str, cfg: ClientConfig, *, prepared: bool) -> tuple[str, ...]:
    """*text* redacted and split exactly as it is posted.

    A *prepared* body is one emitted part file: its part label counts against
    the comment limit, not the text limit, so it is not split again.
    """
    return plan_parts(
        text,
        home=resolve_home(os.environ),
        worktrees=redaction_anchors(cfg, git_toplevel(), None),
        single=prepared,
    ).bodies


def _missing_parts(
    parts: Sequence[str], comments: Sequence[dict[str, object]], url: str | None
) -> tuple[list[str], object]:
    """The parts not posted yet, and the URL of the first match."""
    if url is not None:
        link = re.compile(re.escape(url) + r"(?!\d)")
        found = _find_comment(comments, lambda body: link.search(body) is not None)
        return ([], found.get("url")) if found is not None else (list(parts), None)
    missing: list[str] = []
    first_url: object = None
    for part in parts:
        found = _find_comment(comments, _same_text(part))
        if found is None:
            missing.append(part)
        elif first_url is None:
            first_url = found.get("url")
    return missing, first_url


def _require_url(kind: str, url: str | None, text: str) -> None:
    if (kind == _KIND_PR_LINK) != (url is not None):
        msg = "--url is required with --kind pr-link, and only there"
        raise click.UsageError(msg)
    if url is not None and url not in text:
        msg = f"the body file does not contain {url}"
        raise CwError(msg)


def _require_github_issue(ticket_id: str, cfg: ClientConfig) -> None:
    """Refuse a tracker or ticket form that ``gh issue`` would misread."""
    if not _tracker_allows_github_fetch(cfg):
        msg = (
            "this client's tracker is not GitHub: fetch the ticket's comments"
            " yourself and pass them with --comments-json"
        )
        raise CwError(msg)
    if _ISSUE_NUMBER.fullmatch(ticket_id) is None:
        msg = "TICKET must be a GitHub issue number"
        raise CwError(msg)


def _post_missing(ticket_id: str, missing: Sequence[str], repo: Path) -> str:
    """Post *missing* and return the first new comment's URL."""
    result = post_parts(ticket_id, missing, cwd=repo)
    if result.status is not PostStatus.POSTED:
        msg = (
            f"comment {result.status}: {result.reason}; {len(result.posted)} of"
            f" {result.parts_total} part(s) confirmed. One may be public without"
            " confirmation. Running this again reads the thread first."
        )
        raise CwError(msg)
    return result.posted[0].url


@guided.command("comment")
@click.argument("ticket")
@_client_option
@click.option(
    "--kind",
    required=True,
    type=click.Choice([_KIND_BODY, _KIND_PR_LINK]),
    help="body: match equal text. pr-link: match the pull request URL.",
)
@click.option(
    "--body-file",
    required=True,
    type=click.Path(path_type=Path, dir_okay=False),
    help="The comment text. Paths and secrets are redacted before it is posted.",
)
@click.option("--url", default=None, help="With --kind pr-link: the PR URL to match.")
@click.option(
    "--comments-json",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Only answer whether the comment is in this list; post nothing.",
)
@handle_errors
def guided_comment(
    ticket: str,
    client: str,
    kind: str,
    body_file: Path,
    url: str | None,
    comments_json: Path | None,
) -> None:
    """Post a comment on TICKET, unless an agent-authored one already matches."""
    cfg = get_client(client)
    text = _read_text(body_file, "body file")
    _require_url(kind, url, text)
    parts = _comment_parts(text, cfg, prepared=comments_json is not None)
    if comments_json is not None:
        missing, found = _missing_parts(parts, _load_comments(comments_json), url)
        _emit({"present": not missing, "posted": False, "url": found})
        return
    ticket_id = _ticket_id(ticket)
    _require_github_issue(ticket_id, cfg)
    repo = _git_dir(cfg)
    comments = fetch_thread(ticket_id, cwd=repo)
    if comments is None:
        msg = f"could not read the comments of {ticket_id}; nothing was posted"
        raise CwError(msg)
    missing, found = _missing_parts(parts, comments, url)
    if missing:
        found = _post_missing(ticket_id, missing, repo)
    _emit({"present": not missing, "posted": bool(missing), "url": found})
