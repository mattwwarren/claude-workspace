"""Auto-discovery of authored PRs and recovery of reviewed PRs."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from review_monitor_lib.lifecycle import cmd_register
from review_monitor_lib.shell import _get_our_username, _run_gh
from review_monitor_lib.state import load_state
from review_monitor_lib.threads import _extract_login

logger = logging.getLogger(__name__)

# Whole-line PR-body marker cw writes on a PR a non-Claude lane shipped. It is a
# discovery filter only: ``discover`` (and review-monitor Step 0.6) skip a PR
# that carries it; plain ``register`` never reads it. A local literal copy, as
# the scripts must not import ``cw``; ``tests/test_review_monitor_lane_docs.py``
# pins it against the writer in ``cw.stage_verification.finalize_result``.
LANE_EXCLUDE_MARKER = "<!-- cw-review-monitor: exclude -->"
_LANE_EXCLUDE_LINE = re.compile(
    rf"^{re.escape(LANE_EXCLUDE_MARKER)}[ \t\r]*$", re.MULTILINE
)


def _body_bucket(body: object) -> str | None:
    """Classify a ``gh search prs`` body for discovery.

    ``"unreadable"`` when *body* is not a string (cannot tell, so do not enrol),
    ``"excluded"`` when a whole line is the exclude marker, else ``None``
    (eligible). A marker quoted mid-line does not count.
    """
    if not isinstance(body, str):
        return "unreadable"
    if _LANE_EXCLUDE_LINE.search(body):
        return "excluded"
    return None


def cmd_discover(repo: str, days: int, repo_path: str) -> dict[str, Any]:
    """Find open PRs authored by the current user in *repo* and register them
    as author-role.

    Per found PR, in order: already monitored (``skipped``, idempotent); dropped
    on purpose (``dropped``); body is not a string (``unreadable``, retried next
    cycle); body carries the exclude marker line (``excluded``); otherwise
    registered. A registration the shared seam refuses because the PR is
    dropped is also filed under ``dropped``. The state read is strict, so an
    unreadable state file raises ``OSError`` rather than enrolling a dropped PR.

    Returns ``{registered, skipped, dropped, excluded, unreadable, repo}``.
    """
    state = load_state(repo, strict=True)
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
    raw = _run_gh(
        [
            "search",
            "prs",
            "--repo",
            repo,
            "--author",
            "@me",
            "--state",
            "open",
            "--created",
            f">={since}",
            "--json",
            "number,title,body",
            "--limit",
            "100",
        ],
    )
    try:
        prs: list[dict[str, Any]] = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        prs = []

    buckets: dict[str, list[int]] = {
        "registered": [],
        "skipped": [],
        "dropped": [],
        "excluded": [],
        "unreadable": [],
    }
    for pr_info in prs:
        pr_number = pr_info.get("number")
        if not isinstance(pr_number, int):
            continue
        key = f"{repo}#{pr_number}"
        if key in state.monitored:
            buckets["skipped"].append(pr_number)
        elif state.is_dropped(key):
            logger.info("cmd_discover: %s is dropped; not enrolling", key)
            buckets["dropped"].append(pr_number)
        elif (body_bucket := _body_bucket(pr_info.get("body"))) is not None:
            logger.info("cmd_discover: %s is %s; not enrolling", key, body_bucket)
            buckets[body_bucket].append(pr_number)
        else:
            sha_raw = _run_gh(
                [
                    "pr",
                    "view",
                    str(pr_number),
                    "--json",
                    "headRefOid",
                    "--jq",
                    ".headRefOid",
                ],
                repo=repo,
            )
            result = cmd_register(
                pr_number=pr_number,
                role="author",
                repo=repo,
                repo_path=repo_path,
                sha=sha_raw.strip(),
                review_id=None,
                threads=[],
                thread_details=None,
                slack_channel=None,
                slack_ts=None,
            )
            # A refusal here means a drop landed after the state read above.
            buckets["registered" if result["registered"] else "dropped"].append(
                pr_number
            )
    return {**buckets, "repo": repo}


def _search_reviewed_prs(repo: str, days: int, our_username: str) -> list[int]:
    """Return numbers of open PRs the current user reviewed in the past *days*.

    PRs authored by the current user are excluded — you cannot be a reviewer on
    your own PR, and ``gh search --reviewed-by`` can still surface them (e.g. a
    review left before authorship changed). Those belong to ``discover``, not
    here.
    """
    since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
    raw = _run_gh(
        [
            "search",
            "prs",
            "--repo",
            repo,
            "--reviewed-by",
            "@me",
            "--state",
            "open",
            "--updated",
            f">={since}",
            "--json",
            "number,author",
            "--limit",
            "100",
        ],
    )
    try:
        prs: list[dict[str, Any]] = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []
    return [
        p["number"]
        for p in prs
        if isinstance(p.get("number"), int)
        and (p.get("author") or {}).get("login") != our_username
    ]


def _our_reviews(pr_number: int, repo: str, our_username: str) -> list[dict[str, Any]]:
    """Return the current user's reviews on a PR, oldest-first."""
    raw = _run_gh(
        [
            "api",
            f"repos/{repo}/pulls/{pr_number}/reviews",
            "--jq",
            f'[.[] | select(.user.login=="{our_username}")]',
        ],
    )
    try:
        result: list[dict[str, Any]] = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []
    return result


def _our_unresolved_threads(
    pr_number: int, repo: str, our_username: str
) -> list[dict[str, Any]]:
    """Return unresolved review threads on a PR whose first comment is the
    current user's.

    Resolved threads, and threads opened by other reviewers, are excluded — only
    our own still-open review points are returned.
    """
    raw = _run_gh(["review", "view", str(pr_number), "--json"], repo=repo)
    try:
        data: dict[str, Any] = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []
    out: list[dict[str, Any]] = []
    for thread in data.get("threads") or []:
        tid = thread.get("id", "")
        comments: list[dict[str, Any]] = thread.get("comments", [])
        if not tid or not comments:
            continue
        if thread.get("isResolved", False):
            continue
        if _extract_login(comments[0]) != our_username:
            continue
        out.append(thread)
    return out


def _recover_one_review(
    pr_number: int, repo: str, repo_path: str, our_username: str
) -> str:
    """Register one reviewed-but-unmonitored PR if it still needs watching.

    Returns the verdict ``"recovered"``, ``"already_approved"``,
    ``"no_open_threads"``, or ``"completed"`` when ``cmd_register`` refused
    because the PR was dropped in the meantime.
    """
    our_reviews = _our_reviews(pr_number, repo, our_username)
    if our_reviews and our_reviews[-1].get("state") == "APPROVED":
        # We already signed off — a lingering unresolved thread is the author's
        # to close, not a reason to re-open monitoring.
        return "already_approved"

    open_threads = _our_unresolved_threads(pr_number, repo, our_username)
    if not open_threads:
        return "no_open_threads"

    # Register at the SHA of our most recent review so the author's later
    # commits surface as a delta. Fall back to current HEAD if the review
    # commit can't be resolved (delta detection is then a no-op until the
    # next push, which is still correct).
    sha = (our_reviews[-1].get("commit_id") or "").strip() if our_reviews else ""
    if not sha:
        sha = _run_gh(
            [
                "pr",
                "view",
                str(pr_number),
                "--json",
                "headRefOid",
                "--jq",
                ".headRefOid",
            ],
            repo=repo,
        ).strip()

    result = cmd_register(
        pr_number=pr_number,
        role="reviewer",
        repo=repo,
        repo_path=repo_path,
        sha=sha,
        review_id=None,
        threads=[t["id"] for t in open_threads],
        thread_details=[
            {"id": t["id"], "file": t.get("path", ""), "line": t.get("line")}
            for t in open_threads
        ],
        slack_channel=None,
        slack_ts=None,
    )
    return "recovered" if result["registered"] else "completed"


def cmd_recover_reviews(repo: str, days: int, repo_path: str) -> dict[str, Any]:
    """Recover open PRs the current user reviewed but never registered for monitoring.

    Detects the "review left, register skipped" failure mode: a delta review,
    ship-it review, or manual review posted threads on a PR, but the PR never
    entered the monitor — the register call crashed, was skipped, or the review
    predates monitoring. Without recovery those PRs go un-tracked: no delta
    review, no nudge, no approval-on-resolution.

    Each recovered PR is registered as reviewer-role at the SHA of our most
    recent review, so commits the author pushes afterwards surface as a delta.

    Idempotent. A PR is skipped — not recovered — when it is already monitored,
    already in the completed history (a dropped PR is completed history too),
    our latest review on it is an approval, or it has no unresolved threads of
    ours. In every one of those cases there is nothing left for the monitor to
    do. The state read is strict, so an unreadable state file raises ``OSError``.

    Returns ``{recovered, skipped_monitored, skipped_completed,
    skipped_already_approved, skipped_no_open_threads, repo}``.
    """
    state = load_state(repo, strict=True)
    our_username = _get_our_username()
    buckets: dict[str, list[int]] = {
        "recovered": [],
        "skipped_monitored": [],
        "skipped_completed": [],
        "skipped_already_approved": [],
        "skipped_no_open_threads": [],
    }
    for pr_number in _search_reviewed_prs(repo, days, our_username):
        key = f"{repo}#{pr_number}"
        if key in state.monitored:
            buckets["skipped_monitored"].append(pr_number)
        elif key in state.completed:
            # Already approved/merged through the monitor — finished, not lost.
            buckets["skipped_completed"].append(pr_number)
        else:
            verdict = _recover_one_review(pr_number, repo, repo_path, our_username)
            bucket = "recovered" if verdict == "recovered" else f"skipped_{verdict}"
            buckets[bucket].append(pr_number)
    return {**buckets, "repo": repo}
