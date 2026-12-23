"""PR reads: view, branch PR lookups, PR head, open-PR existence."""

from __future__ import annotations

import json
import re
import subprocess as _sp
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from pathlib import Path


_GH_PR_STATE_MERGED = "MERGED"


_GH_PR_STATE_CLOSED = "CLOSED"


_GH_PR_STATE_OPEN = "OPEN"


_PR_EXISTS_TIMEOUT = 10


_PR_VIEW_TIMEOUT = 15


# Field list hydrated per PR by the serve-tick pass (GitHub #929). Order is
# asserted by tests/test_gh.py — keep it in sync with the decision-table spec.
_PR_VIEW_FIELDS = (
    "state,mergeable,mergeStateStatus,statusCheckRollup,"
    "reviewDecision,isDraft,reviewRequests,comments"
)


# Field list read by the RFC 0016 adoption intake (``cw.adopt_pr``) for one
# PR. Deliberately separate from ``_PR_VIEW_FIELDS``: hydration is a throttled
# best-effort observer and must not grow ``headRefOid`` (#2943 R2b). Order is
# asserted by tests/test_gh.py.
PR_ADOPT_FIELDS = (
    "state,isCrossRepository,isDraft,mergeable,mergeStateStatus,"
    "statusCheckRollup,headRefName,headRefOid,baseRefName,url"
)


_PR_URL_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


def parse_pr_url(pr_url: str) -> tuple[str, int] | None:
    """Parse ``(owner/repo, pr_number)`` from a GitHub PR URL, or None."""
    match = _PR_URL_RE.search(pr_url)
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def github_pr_url(repo: str, pr_number: int) -> str:
    """Build a PR's github.com URL from its ``owner/repo`` slug and number.

    Shared by every ``WatchedPr`` producer (RFC 0011 S2) so the format lives
    in exactly one place; round-trips through :func:`parse_pr_url`.
    """
    return f"https://github.com/{repo}/pull/{pr_number}"


def _fetch_pr_state(
    pr_number: int, timeout: int, *, cwd: Path | None = None
) -> str | None:
    """Return the state string for the given PR number, or None on any error."""
    try:
        result = _sp.run(
            ["gh", "pr", "view", str(pr_number), "--json", "state"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except FileNotFoundError:
        raise
    except (OSError, _sp.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None

    try:
        pr_data: dict[str, Any] = json.loads(result.stdout)
        return str(pr_data.get("state", ""))
    except ValueError:
        return None


def fetch_pr_view(
    pr_ref: str,
    *,
    timeout: int = _PR_VIEW_TIMEOUT,
    fields: str = _PR_VIEW_FIELDS,
    cwd: Path | None = None,
) -> dict[str, Any] | None:
    """Return the parsed ``gh pr view --json`` response for *pr_ref*, or None.

    *pr_ref* may be a full PR URL (``gh`` infers owner/repo) or a PR number.
    Fetches the ``_PR_VIEW_FIELDS`` set consumed by ``cw.pr_hydrate`` unless
    *fields* names another comma-separated set (``fetch_pr_head`` does); *cwd*
    scopes the call to a client's repo, as for :func:`add_pr_reviewer`.

    Returns None on ANY failure — non-zero exit, timeout, malformed JSON, or a
    missing ``gh`` binary — so the best-effort hydration pass never raises.
    """
    try:
        result = _sp.run(
            ["gh", "pr", "view", pr_ref, "--json", fields],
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
        data = json.loads(result.stdout)
    except (ValueError, AttributeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


# Most PRs ``fetch_branch_prs`` asks gh for; a head branch rarely has more.
_BRANCH_PRS_LIMIT = 5


class BranchPr(NamedTuple):
    """One PR whose head is a given branch, as ``gh pr list`` reports it.

    ``state`` is gh's own ``OPEN``/``CLOSED``/``MERGED`` string; ``merged_at``
    is gh's ``mergedAt`` ISO string, or None for an unmerged PR (gh renders it
    as ``null``).
    """

    number: int
    url: str
    state: str
    merged_at: str | None


def _parse_branch_pr(item: object) -> BranchPr | None:
    """Parse one ``gh pr list`` item, or None when its shape is not the contract.

    ``number`` must be a non-bool int, ``url`` and ``state`` strings, and
    ``mergedAt`` a string, ``null`` or absent.
    """
    if not isinstance(item, dict):
        return None
    number = item.get("number")
    url = item.get("url")
    state = item.get("state")
    merged_at = item.get("mergedAt")
    if (
        type(number) is not int
        or not isinstance(url, str)
        or not isinstance(state, str)
        or not (merged_at is None or isinstance(merged_at, str))
    ):
        return None
    return BranchPr(number=number, url=url, state=state, merged_at=merged_at)


def fetch_branch_prs(
    branch: str, timeout: int = _PR_VIEW_TIMEOUT, *, cwd: Path | None = None
) -> tuple[list[BranchPr] | None, bool]:
    """Return (prs, gh_available) for every PR whose head is *branch* (#2715).

    Runs ``gh pr list --head <branch> --state all`` (at most
    ``_BRANCH_PRS_LIMIT`` PRs, in gh's order) with the same ladder as
    :func:`_fetch_branch_merged_pr`:

      (prs, True)   -- the branch's PRs, any state
      ([], True)    -- no PR for the branch
      (None, True)  -- transient error (timeout, OSError, non-zero exit,
                       malformed JSON, a non-list payload, or an item that is
                       not the documented shape)
      (None, False) -- gh binary not found (FileNotFoundError)
    """
    try:
        result = _sp.run(
            [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "all",
                "--json",
                "number,url,state,mergedAt",
                "--limit",
                str(_BRANCH_PRS_LIMIT),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except FileNotFoundError:
        return None, False
    except (OSError, _sp.TimeoutExpired):
        return None, True
    if result.returncode != 0:
        return None, True
    return _parse_branch_prs(result.stdout), True


def _parse_branch_prs(stdout: str) -> list[BranchPr] | None:
    """Parse ``gh pr list``'s JSON list, or None when any part is malformed."""
    try:
        data = json.loads(stdout)
    except (ValueError, AttributeError):
        return None
    if not isinstance(data, list):
        return None
    prs = [_parse_branch_pr(item) for item in data]
    if any(pr is None for pr in prs):
        return None
    return [pr for pr in prs if pr is not None]


_PR_HEAD_FIELDS = "headRefName,headRefOid,baseRefName,state,autoMergeRequest"


class PrHead(NamedTuple):
    """A PR's head, base branch, state and whether auto-merge is armed (#2771)."""

    ref_name: str
    oid: str
    base_ref_name: str
    state: str
    auto_merge_armed: bool


def fetch_pr_head(
    pr_ref: str, *, timeout: int = _PR_VIEW_TIMEOUT, cwd: Path | None = None
) -> PrHead | None:
    """Read *pr_ref*'s head, base, state and armed state in one ``gh`` call.

    ``gh pr view --json headRefName,headRefOid,baseRefName,state,autoMergeRequest``
    through :func:`fetch_pr_view`: an ``autoMergeRequest`` of ``null`` is
    unarmed, an object is armed. Fails closed to None on anything
    :func:`fetch_pr_view` rejects, a missing ``autoMergeRequest`` key, an
    ``autoMergeRequest`` that is neither null nor an object, or a missing /
    non-string name, oid, base or state, so a caller can never mistake an
    unreadable PR for an unarmed one.
    """
    data = fetch_pr_view(pr_ref, timeout=timeout, fields=_PR_HEAD_FIELDS, cwd=cwd)
    if data is None:
        return None
    return _parse_pr_head(data)


def _parse_pr_head(data: dict[str, Any]) -> PrHead | None:
    """Build a :class:`PrHead` from *data*, or None for any unexpected shape."""
    if "autoMergeRequest" not in data:
        return None
    name, oid, base, state, auto_merge = (
        data.get("headRefName"),
        data.get("headRefOid"),
        data.get("baseRefName"),
        data.get("state"),
        data["autoMergeRequest"],
    )
    if not all(isinstance(v, str) for v in (name, oid, base, state)):
        return None
    if auto_merge is not None and not isinstance(auto_merge, dict):
        return None
    return PrHead(
        ref_name=str(name),
        oid=str(oid),
        base_ref_name=str(base),
        state=str(state),
        auto_merge_armed=auto_merge is not None,
    )


_PR_CHECKS_FIELDS = "name,workflow,bucket,state,link"


# ``gh pr checks --required`` exits 0 (all pass), 8 (pending) or 1 (a check
# failed) while still printing the JSON list; any other code is a gh failure.
_PR_CHECKS_JSON_EXIT_CODES = frozenset({0, 1, 8})


_GH_BUCKET_FAIL = "fail"
_GH_BUCKET_PENDING = "pending"
_GH_BUCKET_CANCEL = "cancel"


# ``gh pr checks --required`` does NOT print ``[]`` for a PR with checks but no
# required ones: it exits 1 with empty stdout and this stderr (Deferred Premise
# 1, captured in tests/fixtures/gh_pr_checks_required_none.json). That is a
# successful lookup with nothing required failing. The sibling "no checks
# reported" message (no rollup at all) stays unknown: it is matched only to set
# ``RequiredChecksRead.none_reported``.
_NO_REQUIRED_CHECKS_STDERR = "no required checks reported on the"
_NO_CHECKS_STDERR = "no checks reported on the"


class RequiredCheck(NamedTuple):
    """One required check from ``gh pr checks --required``."""

    name: str
    workflow: str
    link: str


class RequiredChecksRead(NamedTuple):
    """The required checks that are not finished green, by state (#4424).

    Three ``None`` lists mean unknown. ``none_reported`` then says gh reported
    no check at all for the PR head, rather than failing or being unreadable.
    """

    failing: list[RequiredCheck] | None
    pending: list[RequiredCheck] | None
    cancelled: list[RequiredCheck] | None
    none_reported: bool


_UNKNOWN_CHECKS = RequiredChecksRead(None, None, None, none_reported=False)


def _parse_required_checks(stdout: str) -> RequiredChecksRead | None:
    """Parse ``gh pr checks --required --json`` stdout, grouped by bucket.

    ``None`` means unknown: empty, non-JSON or non-list stdout, or ANY entry
    that is not an object with string ``name`` and ``bucket`` (a malformed
    entry could be a failing check, so a shortened list must never be
    returned; precedent :func:`_parse_branch_prs`). A passing or skipped check
    is in no list.
    """
    try:
        data = json.loads(stdout)
    except (ValueError, AttributeError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    checks = RequiredChecksRead([], [], [], none_reported=False)
    by_bucket = {
        _GH_BUCKET_FAIL: checks.failing,
        _GH_BUCKET_PENDING: checks.pending,
        _GH_BUCKET_CANCEL: checks.cancelled,
    }
    for item in data:
        if not isinstance(item, dict):
            return None
        name, bucket = item.get("name"), item.get("bucket")
        if not isinstance(name, str) or not isinstance(bucket, str):
            return None
        listed = by_bucket.get(bucket)
        if listed is None:
            continue
        workflow, link = item.get("workflow"), item.get("link")
        listed.append(
            RequiredCheck(
                name=name,
                workflow=workflow if isinstance(workflow, str) else "",
                link=link if isinstance(link, str) else "",
            )
        )
    return checks


def fetch_required_failing_checks(
    pr_ref: str, *, timeout: int = _PR_VIEW_TIMEOUT, cwd: Path | None = None
) -> list[RequiredCheck] | None:
    """Read *pr_ref*'s failing REQUIRED checks via ``gh pr checks --required``.

    Contract (R5): ``None`` means the lookup failed or could not be parsed
    (timeout, ``OSError``, missing ``gh``, an exit code outside 0/1/8, empty
    or non-JSON output, a non-list, or any malformed entry): unknown. ``[]``
    means the lookup succeeded and no required check is failing, including
    gh's "no required checks reported" error for a PR with none required. A
    caller must test ``is None``, never truthiness.
    """
    return read_required_checks(pr_ref, timeout=timeout, cwd=cwd).failing


def read_required_checks(
    pr_ref: str, *, timeout: int = _PR_VIEW_TIMEOUT, cwd: Path | None = None
) -> RequiredChecksRead:
    """Read *pr_ref*'s failing, pending and cancelled REQUIRED checks (#4424).

    One ``gh pr checks --required`` call. gh's "no required checks reported"
    (checks exist, none is required) gives three empty lists.
    """
    try:
        result = _sp.run(
            ["gh", "pr", "checks", pr_ref, "--required", "--json", _PR_CHECKS_FIELDS],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except (FileNotFoundError, OSError, _sp.TimeoutExpired):
        return _UNKNOWN_CHECKS
    if result.returncode == 1 and not (result.stdout or "").strip():
        stderr = result.stderr or ""
        if _NO_REQUIRED_CHECKS_STDERR in stderr:
            return RequiredChecksRead([], [], [], none_reported=False)
        return _UNKNOWN_CHECKS._replace(none_reported=_NO_CHECKS_STDERR in stderr)
    if result.returncode not in _PR_CHECKS_JSON_EXIT_CODES:
        return _UNKNOWN_CHECKS
    return _parse_required_checks(result.stdout) or _UNKNOWN_CHECKS


class OpenPrLookup(NamedTuple):
    """Result of :func:`pr_exists_for_branch` (#2740).

    ``open_pr``:
      True   — an open PR exists for this branch
      False  — no open PR
      None   — transient error (timeout, non-zero exit, JSON parse failure)

    ``gh_available``:
      False  — gh binary not found (FileNotFoundError)
      True   — binary present (even if the call failed transiently)

    ``url``: the first open PR's URL as gh lists it, or None when there is no
    open PR, the lookup failed, or gh's item carried no usable ``url``. A None
    URL never weakens ``open_pr``: the bool alone is the gate contract.
    """

    open_pr: bool | None
    gh_available: bool
    url: str | None = None


def _first_open_pr_url(data: object) -> str | None:
    """The first ``gh pr list`` item's non-empty string ``url``, else None."""
    if not isinstance(data, list) or not data:
        return None
    first = data[0]
    if not isinstance(first, dict):
        return None
    url = first.get("url")
    return url if isinstance(url, str) and url else None


def pr_exists_for_branch(
    branch: str, *, timeout: int = _PR_EXISTS_TIMEOUT, cwd: Path | None = None
) -> OpenPrLookup:
    """Return whether *branch* has an open PR, gh's availability, and its URL.

    See :class:`OpenPrLookup` for the three fields. Every failure is
    fail-open (``open_pr`` None) and carries no URL; with several open PRs
    on the branch the URL is the first one gh lists.

    *cwd* scopes the ``gh`` call to a client's repo (defaults to None, i.e.
    ambient CWD); multi-client callers MUST pass it (GitHub #1269/#1279).
    """
    try:
        result = _sp.run(
            [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "number,url",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except FileNotFoundError:
        return OpenPrLookup(None, False)
    except (OSError, _sp.TimeoutExpired):
        return OpenPrLookup(None, True)

    if result.returncode != 0:
        return OpenPrLookup(None, True)

    try:
        data: list[dict[str, object]] = json.loads(result.stdout)
        return OpenPrLookup(len(data) > 0, True, _first_open_pr_url(data))
    except (ValueError, AttributeError):
        return OpenPrLookup(None, True)


#: The ``--limit`` of :func:`fetch_open_pr_heads`; a listing that reaches it
#: is treated as truncated and fails closed (#3062).
_OPEN_PR_HEADS_LIMIT = 1000


class OpenPrHead(NamedTuple):
    """One open PR's number, head and base branch, as ``gh pr list`` reports it."""

    number: int
    head_ref_name: str
    base_ref_name: str


def _parse_open_pr_heads(stdout: str) -> list[OpenPrHead] | None:
    try:
        data = json.loads(stdout)
    except (ValueError, AttributeError):
        return None
    if not isinstance(data, list) or len(data) >= _OPEN_PR_HEADS_LIMIT:
        return None
    heads: list[OpenPrHead] = []
    for item in data:
        if not isinstance(item, dict):
            return None
        number = item.get("number")
        ref = item.get("headRefName")
        base = item.get("baseRefName")
        if type(number) is not int or not isinstance(ref, str):
            return None
        if not isinstance(base, str):
            return None
        heads.append(OpenPrHead(number, ref, base))
    return heads


def fetch_open_pr_heads(
    author: str | None,
    *,
    timeout: int = _PR_VIEW_TIMEOUT,
    cwd: Path | None = None,
) -> list[OpenPrHead] | None:
    """Every open PR's ``(number, headRefName, baseRefName)``, or None (#3062).

    *author* (``@me`` or a login) narrows the listing to ``--author``; None
    lists every open PR. Fails closed: a non-zero exit, timeout, missing
    ``gh``, malformed JSON, an item off the documented shape (including a
    missing or non-string ``baseRefName``, RFC 0020 S3b), or a listing
    that reaches ``_OPEN_PR_HEADS_LIMIT`` (possibly truncated) is None.
    """
    argv = ["gh", "pr", "list", "--state", "open"]
    if author is not None:
        argv += ["--author", author]
    argv += [
        "--json",
        "number,headRefName,baseRefName",
        "--limit",
        str(_OPEN_PR_HEADS_LIMIT),
    ]
    try:
        result = _sp.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except (OSError, _sp.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return _parse_open_pr_heads(result.stdout)


def fetch_pr_changed_files(
    pr_number: int,
    *,
    timeout: int = _PR_VIEW_TIMEOUT,
    cwd: Path | None = None,
) -> list[str] | None:
    """The files PR *pr_number* changes (``gh pr diff --name-only``), or None.

    Fails closed to None on a non-zero exit, timeout or a missing ``gh``.
    """
    try:
        result = _sp.run(
            ["gh", "pr", "diff", str(pr_number), "--name-only"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            cwd=cwd,
        )
    except (OSError, _sp.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line.strip()]
