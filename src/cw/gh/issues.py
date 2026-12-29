"""Issue reads, comments and the agent-authorship marker."""

from __future__ import annotations

import json
import re
import subprocess as _sp
from typing import TYPE_CHECKING, Any

from cw.gh.probes import current_gh_login
from cw.gh.runner import _POST_COMMENT_TIMEOUT_SECONDS, FETCH_COMMENTS_TIMEOUT

if TYPE_CHECKING:
    from pathlib import Path


_PLAN_MARKER = "<!-- plan-spec-reviewed"
_PLAN_SOUNDNESS_MARKER = "<!-- plan-soundness-reviewed"
#: The marker of a pre-flight resolutions comment or ticket-body section.
RESOLUTIONS_MARKER = "<!-- auto-dev-preflight-resolutions -->"


# Provenance marker appended to every tracker comment this module posts
# (GitHub #2097). An automated session posts under the operator's own gh
# identity, so a comment it writes is byte-indistinguishable from one the
# operator typed -- a later stage read exactly such a comment as a binding
# operator directive and exited on an invented blocker reason. Every comment
# written through post_issue_comment therefore carries this marker unless the
# caller passes operator_authored=True, and so does every comment an operator
# command prints for its caller to post (approve, resolve, review settle).
# The consumer-side trust rule lives in docs/headless-contract.md section 14
# ("Comment provenance"); this constant is the machine-readable half.
AGENT_COMMENT_MARKER = "<!-- cw-agent-authored -->"
#: The start of the audit comment ``cw dev-queue approve`` prints, with or
#: without a draft fingerprint. It records an approval; it is not one. An older
#: cw posted it without the agent marker, so the prefix is still checked.
PLAN_APPROVED_AUDIT_PREFIX = "<!-- auto-dev-plan-approved"
#: The header of the comment a park posts with blocking review findings: the
#: REVIEW park saves its body for a regressed IMPL (#3762) and the codex PLAN
#: revision cycle posts one on exhaustion (#3464).
BLOCKING_FINDINGS_HEADER = "## Blocking Review Findings"
#: Pipeline-authored comment headers: a comment opening with one quotes the
#: resolutions marker but never directs anything (constraint discovery and the
#: codex PLAN tracker read both drop it).
PIPELINE_FIXED_HEADERS = (
    "## Multi-Marker Gate Blocked",
    "## Pending Verification Scan",
    BLOCKING_FINDINGS_HEADER,
    "## Operator-Actionable Review Findings",
)
#: The ``(part i of n)`` label ``cw.tracker_post.wrap_part`` puts first in a split.
_PART_LABEL = re.compile(r"\(part (?P<index>[0-9]+) of (?P<total>[0-9]+)\)\n\n")
#: Launches of the issue-association lookup: the first, and one retry.
_ASSOCIATION_ATTEMPTS = 2
# Fail-closed fallback for a comment that carries no marker but says in its own
# text that an agent wrote or relayed it (#2617: an orchestrator relayed operator
# words through the tracker MCP, unmarked). The phrase set is closed and narrow;
# the prose list in docs/headless-contract.md section 14 is drift-guarded
# against it. Bare "on behalf of the user" is excluded on purpose.
_AGENT_NOUN = r"(?:(?:an?|the)\s+)?(?:orchestrator|agent|assistant|claude|ai)\b"
_OPERATOR_S = "operator(?:['\u2019]s)?"
_SELF_DISCLOSURE_RE = re.compile(
    "|".join(
        (
            rf"\b(?:authored|written|drafted|posted|relayed)\s+by\s+{_AGENT_NOUN}",
            r"\brelayed\s+on\s+behalf\s+of\b",
            r"\bon\s+behalf\s+of\s+the\s+operator\b",
            rf"\bposted\s+under\s+the\s+{_OPERATOR_S}\s+(?:own\s+)?"
            r"(?:account|identity|login|credentials)\b",
            rf"\brelaying\s+the\s+{_OPERATOR_S}\s+"
            r"(?:words|text|instructions|dictation|directives?)\b",
        )
    ),
    re.IGNORECASE,
)


def _fetch_issue_json(
    ticket_id: str, fields: str, timeout: int, cwd: Path | None
) -> dict[str, Any] | None:
    """Run ``gh issue view`` and return its JSON object, or None on failure."""
    return _gh_json(["issue", "view", ticket_id, "--json", fields], timeout, cwd)


def _gh_json(args: list[str], timeout: int, cwd: Path | None) -> dict[str, Any] | None:
    """Run ``gh`` with *args* and return its JSON object, or None on failure."""
    try:
        result = _sp.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except (FileNotFoundError, OSError, _sp.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None
    try:
        data: object = json.loads(result.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def fetch_issue_comments(
    ticket_id: str, timeout: int, *, cwd: Path | None = None
) -> list[dict[str, Any]] | None:
    """Return the issue's comments list, or None on any fetch/parse error.

    *cwd* scopes the ``gh`` call to a client's repo (defaults to None, i.e.
    ambient CWD); multi-client callers MUST pass it, mirroring
    ``post_issue_comment``'s cwd contract (GitHub #1269/#1279/#1419).

    Public since #1730: the codex review backend inlines the live comment
    thread into every reviewer prompt, so this is no longer a module-private
    helper of ``fetch_approved_plan_comment``. Behavior is unchanged.
    """
    data = _fetch_issue_json(ticket_id, "comments", timeout, cwd)
    if data is None:
        return None
    comments = data.get("comments") or []
    return comments if isinstance(comments, list) else None


def fetch_issue_snapshot(
    ticket_id: str, timeout: int, *, cwd: Path | None = None
) -> dict[str, Any] | None:
    """Return the issue's title, body, url and comments, or None on any error.

    One ``gh issue view --json title,body,url,comments`` call (RFC 0019 R17),
    shaped after :func:`fetch_issue_comments`. The dict is returned as ``gh``
    reports it; ``cw.ticket_snapshot`` maps the fields. Returns None on a
    failed call, malformed JSON, or a field of the wrong type. *cwd* scopes the
    call to the client's repo; multi-client callers MUST pass it.
    """
    data = _fetch_issue_json(ticket_id, "title,body,url,comments", timeout, cwd)
    if data is None or not _snapshot_shape_ok(data):
        return None
    return data


def _snapshot_shape_ok(data: dict[str, Any]) -> bool:
    """True when *data* carries the four envelope fields with the right types."""
    return (
        isinstance(data.get("title"), str)
        and isinstance(data.get("body"), str)
        and "url" in data
        and (data["url"] is None or isinstance(data["url"], str))
        and isinstance(data.get("comments"), list)
    )


def fetch_issue_body(
    ticket_id: str, timeout: int, *, cwd: Path | None = None
) -> str | None:
    """Return the issue's raw body text, or None on any fetch/parse error.

    Shaped after :func:`fetch_issue_comments` (same *cwd* contract: multi-client
    callers MUST pass it). The string is returned exactly as ``gh issue view
    --json body`` reports it; ``cw.plan_fingerprint.compute_body_sha``
    normalizes it before hashing (#2761). ``cw dev-queue approve``'s advisory
    ticket-body drift check (#2311) and ``cw body-sha`` both hash this value,
    and the drift check fails open on None.
    """
    data = _fetch_issue_json(ticket_id, "body", timeout, cwd)
    if data is None:
        return None
    body = data.get("body")
    return body if isinstance(body, str) else None


def fetch_issue_state(
    ticket_id: str, timeout: int, *, cwd: Path | None = None
) -> str | None:
    """Return the issue's ``state`` (``OPEN``/``CLOSED``), or None on any error.

    Shaped after :func:`fetch_issue_body` (same *cwd* contract). Review-debt
    filing reads it to tell an open debt ticket from a closed one, and the
    close sweep re-reads it after a failed close (#3044). None means unknown:
    a non-zero exit, a timeout, a missing ``gh`` or malformed JSON.
    """
    data = _fetch_issue_json(ticket_id, "state", timeout, cwd)
    if data is None:
        return None
    state = data.get("state")
    return state if isinstance(state, str) else None


def fetch_issue_author_association(
    ticket_id: str, timeout: int, *, cwd: Path | None = None
) -> str | None:
    """Return the issue author's ``author_association``, or None when unknown.

    ``gh issue view --json`` has no such field, so this reads the REST issue
    object; ``gh`` fills ``{owner}/{repo}`` from *cwd*'s repository, the one
    ``gh issue view`` reads there. Same *cwd* contract as
    :func:`fetch_issue_comments`. One failed call would leave a trusted body
    unbound, so any outcome without a string value is tried once more.
    """
    args = ["api", f"repos/{{owner}}/{{repo}}/issues/{ticket_id}"]
    for _ in range(_ASSOCIATION_ATTEMPTS):
        data = _gh_json(args, timeout, cwd)
        association = None if data is None else data.get("author_association")
        if isinstance(association, str):
            return association
    return None


def unlabelled(body: str) -> tuple[str, int, int]:
    """``(text, index, total)``: the body past its part label; unlabelled is 1 of 1."""
    text = body.lstrip()
    match = _PART_LABEL.match(text)
    if match is None:
        return text, 1, 1
    return text[match.end() :], int(match["index"]), int(match["total"])


def has_pipeline_header(body: str) -> bool:
    """A pipeline fixed header, with an optional ``(part i of N)`` label stripped."""
    text, _, _ = unlabelled(body)
    return text.startswith(PIPELINE_FIXED_HEADERS)


def is_plan_of_record(body: str) -> bool:
    """Either sign-off marker; the ``approved_plan`` purpose reads only the first."""
    return _PLAN_MARKER in body or _PLAN_SOUNDNESS_MARKER in body


def _comment_has_marker(comment: dict[str, Any]) -> bool:
    """Return True if *comment*'s body contains the plan-review marker."""
    body = comment.get("body", "")
    return isinstance(body, str) and _PLAN_MARKER in body


def is_agent_authored(body: str) -> bool:
    """Return True if *body* was written by the pipeline or an agent (#2097, #2617).

    The marker :func:`post_issue_comment` appends is the machine channel. An
    unmarked body still counts when its own text self-discloses non-operator
    authorship (:data:`_SELF_DISCLOSURE_RE`), so a relayed comment cannot pass
    as operator-typed. Policy-free predicate: it answers "was this written by
    the pipeline or an agent under the operator's identity?", not "may this
    comment direct anything". Callers own the trust decision.
    """
    return AGENT_COMMENT_MARKER in body or _SELF_DISCLOSURE_RE.search(body) is not None


def fetch_approved_plan_comment(
    ticket_id: str,
    *,
    timeout: int = FETCH_COMMENTS_TIMEOUT,
    cwd: Path | None = None,
) -> str | None:
    """Return the body of the latest approved plan comment on a GitHub issue.

    *cwd* is the repository directory the comments fetch runs in; ``gh``
    resolves the issue against that repo's remote. ``None`` is the ambient
    working directory, which is only correct on a single-client host: callers
    that know the ticket's client MUST pass its repo path (#2884, same bug
    class as #2798). The identity lookup stays unscoped -- ``gh api user`` is
    a per-user fact, not a per-repo one (GitHub #1269 R3).

    Scans issue comments in reverse order (newest first) for the first one
    containing the ``<!-- plan-spec-reviewed`` marker written by auto-dev-plan
    AND authored by the currently-authenticated ``gh`` identity. A
    marker-bearing comment from any other commenter is skipped (not
    scan-terminating) — it does not count as "no reviewed plan," it simply
    isn't authoritative, so scanning continues for an older trusted match.

    Returns None when:
    - gh binary is absent or returns an error
    - the response cannot be parsed
    - no comment carries the plan marker (Stage 1 not yet complete)
    - no marker-bearing comment is authored by the currently-authenticated
      ``gh`` identity, or that identity cannot be resolved (fail-closed)
    """
    comments = fetch_issue_comments(ticket_id, timeout, cwd=cwd)
    if comments is None:
        return None

    if not any(_comment_has_marker(c) for c in comments):
        return None

    trusted_login = current_gh_login(timeout=timeout)
    if trusted_login is None:
        return None

    for comment in reversed(comments):
        body = comment.get("body", "")
        if not (isinstance(body, str) and _comment_has_marker(comment)):
            continue
        author = comment.get("author")
        if isinstance(author, dict) and author.get("login") == trusted_login:
            return body
    return None


def post_issue_comment(
    ticket_id: str,
    body: str,
    *,
    timeout: int = _POST_COMMENT_TIMEOUT_SECONDS,
    cwd: Path | None = None,
    operator_authored: bool = False,
) -> _sp.CompletedProcess[bytes] | None:
    """Post *body* as a GitHub issue comment via ``gh issue comment``.

    Returns the completed subprocess (inspect .returncode / .stderr) or None
    if the subprocess could not run / timed out. Policy-free: callers decide
    whether to log or swallow — this neither logs nor raises on gh failure.

    *cwd* scopes the ``gh`` call to a client's repo (defaults to None, i.e.
    ambient CWD); multi-client callers MUST pass it (GitHub #1269/#1279).

    *operator_authored* suppresses the :data:`AGENT_COMMENT_MARKER` provenance
    line this function otherwise appends (GitHub #2097). Pass it only when the
    comment records a decision the operator themselves made through a cw
    command — not merely "an operator started the run this comment came from".
    """
    posted_body = body if operator_authored else agent_marked_body(body)
    try:
        # The body goes on stdin, not argv (#2810): Linux caps one argv string
        # at 131,072 bytes, which a 60,000-character multibyte part can exceed.
        return _sp.run(
            ["gh", "issue", "comment", ticket_id, "--body-file", "-"],
            input=posted_body.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            check=False,
            cwd=cwd,
        )
    except (OSError, _sp.TimeoutExpired):
        return None


def agent_marked_body(body: str) -> str:
    """Return *body* exactly as :func:`post_issue_comment` posts it (#2810).

    The :data:`AGENT_COMMENT_MARKER` follows a blank line. ``cw post-comment``
    compares a read-back comment against this string, so the two stay one
    definition.
    """
    return f"{body}\n\n{AGENT_COMMENT_MARKER}"
