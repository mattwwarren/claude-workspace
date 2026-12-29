"""Build a :class:`TicketSnapshot` from GitHub or from a model-reported stdin document.

GitHub (``github-issues`` clients) is fetched here, with no lock held (ADR-0019):
one ``gh issue view`` call, and one ``gh api`` lookup (retried once) of the issue
author's association, which decides whether a resolutions section in the body
binds (:mod:`cw.ticket_snapshot._binding`). The stdin path is for every other
tracker: the document is cw-defined but its content is model-reported by RFC
design (RFC 0019 trust-cost mitigation 4), so ``agent_authored`` is computed by cw
from each body and is never accepted from the caller. Nor is an author association.

Caps are enforced by the store writer (``enforce_caps``), never truncated here.
A pydantic ``ValidationError`` becomes :class:`SnapshotRefusedError` naming
only field locations and error types, never the offending input value, so no
ticket text reaches an exception message, the CLI output or a log.
"""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from cw.gh.issues import (
    fetch_issue_author_association,
    fetch_issue_snapshot,
    is_agent_authored,
)
from cw.gh.runner import FETCH_COMMENTS_TIMEOUT
from cw.ticket_snapshot._models import (
    SnapshotComment,
    SnapshotRefusedError,
    TicketSnapshot,
    normalize_ticket_id,
)

_log = logging.getLogger(__name__)


class StdinComment(BaseModel):
    """One comment in the stdin document. ``agent_authored`` is never accepted."""

    model_config = ConfigDict(extra="forbid")

    id: str
    author_id: str | None
    author: str | None
    created_at: str
    body: str
    minimized: bool = False


class StdinDocument(BaseModel):
    """The cw-owned stdin shape for non-GitHub trackers (RFC 0019 R4, R16)."""

    model_config = ConfigDict(extra="forbid")

    ticket_url: str | None = None
    title: str
    body: str
    comments: list[StdinComment] = Field(default_factory=list)


def _now() -> datetime:
    return datetime.now(UTC)


def _gh_comment(raw: Any) -> SnapshotComment:
    if not isinstance(raw, dict):
        msg = "gh comment is not an object"
        raise SnapshotRefusedError(msg)
    comment_id = raw.get("id")
    body = raw.get("body")
    created_at = raw.get("createdAt")
    if not isinstance(comment_id, str) or not comment_id:
        msg = "gh comment has no id"
        raise SnapshotRefusedError(msg)
    if not isinstance(body, str):
        msg = "gh comment has no body text"
        raise SnapshotRefusedError(msg)
    if not isinstance(created_at, str):
        msg = "gh comment has no createdAt"
        raise SnapshotRefusedError(msg)
    if "author" not in raw:
        msg = "gh comment has no author field"
        raise SnapshotRefusedError(msg)
    author_login = _gh_author_login(raw["author"])
    minimized = raw.get("isMinimized")
    if not isinstance(minimized, bool):
        msg = "gh comment isMinimized is not a boolean"
        raise SnapshotRefusedError(msg)
    association = raw.get("authorAssociation")
    return SnapshotComment(
        id=comment_id,
        author_id=author_login,
        author=author_login,
        created_at=created_at,
        body=body,
        agent_authored=is_agent_authored(body),
        minimized=minimized,
        author_association=association if isinstance(association, str) else None,
    )


def _gh_author_login(author: Any) -> str | None:
    """The login of a gh ``author``; null is None, any other malformed shape refused.

    A deleted account reports a null author, which is recorded as None. A
    present author with a non-string or missing login is malformed and refused,
    never coerced to None (RFC 0019 T1 review item 28).
    """
    if author is None:
        return None
    login = author.get("login") if isinstance(author, dict) else None
    if not isinstance(login, str):
        msg = "gh comment author has no login"
        raise SnapshotRefusedError(msg)
    return login


def _gh_text(data: dict[str, Any], key: str, *, nullable: bool) -> str | None:
    """A top-level gh string field; a wrong type is refused, never ``str()``-coerced."""
    value = data.get(key)
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        msg = f"gh issue field {key} is not a string"
        raise SnapshotRefusedError(msg)
    return value


def _issue_association(ticket_id: str, cwd: Path) -> str | None:
    """The issue author's association; an unknown one is logged, never refused."""
    association = fetch_issue_author_association(
        ticket_id, FETCH_COMMENTS_TIMEOUT, cwd=cwd
    )
    if association is None:
        _log.warning(
            "ticket snapshot: issue author association unknown ticket_id=%s; the "
            "lookup may have failed, so a resolutions section in the body does not "
            "bind",
            ticket_id,
        )
    return association


def snapshot_from_github(ticket_id: str, client: str, cwd: Path) -> TicketSnapshot:
    """Fetch the issue live (no lock) and map it to a snapshot."""
    normalized = normalize_ticket_id(ticket_id)
    data = fetch_issue_snapshot(normalized, FETCH_COMMENTS_TIMEOUT, cwd=cwd)
    if data is None:
        msg = "gh issue view failed or returned a malformed document"
        raise SnapshotRefusedError(msg)
    raw_comments = data.get("comments")
    if not isinstance(raw_comments, list):
        msg = "gh issue field comments is not a list"
        raise SnapshotRefusedError(msg)
    comments = [_gh_comment(raw) for raw in raw_comments]
    return TicketSnapshot(
        ticket_id=normalized,
        client=client,
        ticket_url=_gh_text(data, "url", nullable=True),
        fetched_at=_now(),
        title=_gh_text(data, "title", nullable=False) or "",
        body=_gh_text(data, "body", nullable=False) or "",
        comments=comments,
        author_association=_issue_association(normalized, cwd),
    )


def parse_stdin_document(text: str) -> StdinDocument:
    """Parse the cw-owned stdin document; refuse anything else.

    A refusal names field locations and error types only, never a value.
    """
    try:
        payload: Any = json.loads(text)
    except (ValueError, RecursionError) as exc:
        msg = "stdin document is not valid JSON"
        raise SnapshotRefusedError(msg) from exc
    try:
        return StdinDocument.model_validate(payload)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['type']}"
            for err in exc.errors()
        )
        msg = f"stdin document refused ({problems})"
        raise SnapshotRefusedError(msg) from None


def snapshot_from_document(
    document: StdinDocument,
    ticket_id: str,
    client: str,
    *,
    fetched_at: datetime | None = None,
) -> TicketSnapshot:
    """Map a parsed document to a snapshot; ``agent_authored`` is computed here.

    *fetched_at* defaults to now; a late submission passes when it was made.
    """
    return TicketSnapshot(
        ticket_id=normalize_ticket_id(ticket_id),
        client=client,
        ticket_url=document.ticket_url,
        fetched_at=fetched_at if fetched_at is not None else _now(),
        title=document.title,
        body=document.body,
        comments=[
            SnapshotComment(
                id=comment.id,
                author_id=comment.author_id,
                author=comment.author,
                created_at=comment.created_at,
                body=comment.body,
                agent_authored=is_agent_authored(comment.body),
                minimized=comment.minimized,
            )
            for comment in document.comments
        ],
    )


def snapshot_from_stdin(text: str, ticket_id: str, client: str) -> TicketSnapshot:
    """Parse the cw-owned stdin document into a snapshot; refuse anything else."""
    normalized = normalize_ticket_id(ticket_id)
    return snapshot_from_document(parse_stdin_document(text), normalized, client)
