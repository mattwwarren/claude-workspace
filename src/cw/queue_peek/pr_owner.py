"""PR ownership evidence for ``cw queue peek`` (#3988).

A peek row may name a PR only when the session owns it. ``resolve_owned_pr``
accepts, in order: the row's own ``pr_url`` / ``adopted_pr_url``, then the PR a
``gh pr create`` printed (the unverified candidate ``parse_transcript``
returns) once one ``gh pr view`` shows its head is the ticket's feature branch
and its repo is the client's ``origin``. Every miss returns None, so a PR link
the session merely read can never reach the merged-PR STOP rule. The sentinel
PR is attributed by the caller before this module is consulted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from cw.config import get_client
from cw.exceptions import CwError
from cw.gh import fetch_pr_view, github_pr_url, parse_pr_url
from cw.models.branch import resolve_feature_branch
from cw.pr_hydrate import _resolve_repo_slug
from cw.worktree import _git_dir

if TYPE_CHECKING:
    from cw.models import TicketTask


class OwnedPr(NamedTuple):
    """A PR the session owns; *state* is set only when verification read it."""

    number: int
    state: str | None


def _verified_candidate(t: TicketTask, ref: tuple[str, int]) -> OwnedPr | None:
    """Return the candidate when its repo and head branch are the ticket's."""
    repo, number = ref
    try:
        client = get_client(t.client)
    except CwError:
        return None
    slug = _resolve_repo_slug(_git_dir(client))
    if slug is None or slug.lower() != repo.lower():
        return None
    view = fetch_pr_view(github_pr_url(repo, number), fields="headRefName,state")
    if view is None:
        return None
    head = view.get("headRefName")
    state = view.get("state")
    if head != resolve_feature_branch(t.ticket_id, client, t):
        return None
    if not isinstance(state, str):
        return None
    return OwnedPr(number, state)


def resolve_owned_pr(
    t: TicketTask, pr_create_ref: tuple[str, int] | None
) -> OwnedPr | None:
    """Return the PR *t*'s session owns, or None when there is no evidence.

    Row evidence needs no I/O. A ``gh pr create`` candidate costs one git
    remote read and one ``gh pr view``, and fails closed on any miss.
    """
    row_ref = parse_pr_url(t.pr_url or t.adopted_pr_url or "")
    if row_ref is not None:
        return OwnedPr(row_ref[1], None)
    if pr_create_ref is None:
        return None
    return _verified_candidate(t, pr_create_ref)
