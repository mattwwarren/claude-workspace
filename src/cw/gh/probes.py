"""``gh`` identity, availability and repo-visibility probes."""

from __future__ import annotations

import json
import re
import subprocess as _sp
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cw._text import redact
from cw.gh.runner import _run_gh_text

if TYPE_CHECKING:
    from pathlib import Path


def current_gh_login(*, timeout: int) -> str | None:
    """Return the login of the currently-authenticated ``gh`` identity.

    This is the identity ``auto-dev-plan`` posts plan-review comments as
    (cw is a single-user tool with no separate bot account, so "the
    operator's own gh login" doubles as the trusted commenter). Returns
    None on any failure to resolve it — gh binary absent, non-zero exit,
    a timeout, or empty stdout after stripping. Callers MUST fail closed
    on None; do not treat it as "trust anyone."

    Also the identity source for :mod:`cw.operator_identity`'s
    process-lifetime GitHub-login cache (RFC 0011 S1).
    """
    try:
        # Why: deliberately unscoped (no cwd) — the gh identity is a
        # per-user account fact, not a per-repo one, so it is repo-independent
        # and must stay global (GitHub #1269 R3).
        result = _sp.run(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError:
        return None
    except (OSError, _sp.TimeoutExpired):
        return None

    if result.returncode != 0:
        return None

    login = result.stdout.strip()
    return login or None


def check_gh_availability(*, timeout: int) -> bool:
    """Return True iff ``gh auth status`` succeeds (RFC 0011 A5).

    The fleet-wide availability preflight probe for ``dispatch_tick``. Fails
    closed (returns False) on any failure to resolve — gh binary absent, a
    non-zero exit, a timeout, or an OSError — so a probe that cannot confirm
    availability never reports the fleet as available.
    """
    try:
        # Why: deliberately unscoped (no cwd) — ``gh auth status`` probes the
        # user's auth session, a repo-independent fact, so it must stay global
        # (GitHub #1269 R3).
        result = _sp.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError:
        return False
    except (OSError, _sp.TimeoutExpired):
        return False
    return result.returncode == 0


def fetch_repo_visibility(*, timeout: int, cwd: Path | None) -> str | None:
    """Return the repo's visibility (``PUBLIC``/``PRIVATE``/``INTERNAL``) or None.

    Shaped after :func:`fetch_issue_body`: runs ``gh repo view --json
    visibility`` in *cwd* and returns None on every failure (gh absent, a
    non-zero exit, a timeout, unparsable JSON, a missing or empty value).
    ``cw post-comment`` refuses to post on None (#2810).
    """
    try:
        result = _sp.run(
            ["gh", "repo", "view", "--json", "visibility"],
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
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    value = data.get("visibility") if isinstance(data, dict) else None
    if not isinstance(value, str) or not value:
        return None
    return value.upper()


_REPO_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def fetch_repo_name_with_owner(*, timeout: int, cwd: Path | None) -> str | None:
    """Return the repo's ``owner/name`` slug, or None.

    Shaped exactly like :func:`fetch_repo_visibility`: runs ``gh repo view
    --json nameWithOwner`` in *cwd* and returns None on every failure (gh
    absent, a non-zero exit, a timeout, unparsable JSON, a missing, non-string
    or empty value, or a value that is not an ``owner/name`` slug). The IMPL
    executor binds repair feedback to the live repository with it.
    """
    try:
        result = _sp.run(
            ["gh", "repo", "view", "--json", "nameWithOwner"],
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
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    value = data.get("nameWithOwner") if isinstance(data, dict) else None
    if not isinstance(value, str) or not _REPO_SLUG.fullmatch(value):
        return None
    return value


_HANDOFF_TIMEOUT_SECONDS = 30
_PUSHERS_JQ = ".[] | select(.permissions.push) | .login"


@dataclass(frozen=True)
class MergeHandoff:
    """Who can merge, and whether auto-merge is off for the open PRs.

    *missing* names each fact that could not be read, with gh's message. An open
    PR in *armed* already has auto-merge on; that is reported, not a failure.
    """

    permission: str = ""
    pushers: tuple[str, ...] = ()
    armed: tuple[int, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        return not self.missing


def _gh_stdout(args: list[str], cwd: Path) -> tuple[str | None, str]:
    """``(stdout, "")`` of a successful gh call, else ``(None, cause)``."""
    proc, available = _run_gh_text(args, _HANDOFF_TIMEOUT_SECONDS, cwd)
    if not available:
        return None, "gh is not installed"
    if proc is None:
        return None, "gh did not finish"
    if proc.returncode != 0:
        lines = proc.stderr.strip().splitlines()
        return None, redact(lines[0]) if lines else f"gh exited {proc.returncode}"
    return proc.stdout, ""


def _parse_json(text: str | None) -> object:
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def _viewer(cwd: Path) -> tuple[str, str, str]:
    """``(slug, permission, cause)``; *cause* is empty when both were read."""
    out, cause = _gh_stdout(
        ["repo", "view", "--json", "nameWithOwner,viewerPermission"], cwd
    )
    if out is None:
        return "", "", cause
    data = _parse_json(out)
    slug = data.get("nameWithOwner") if isinstance(data, dict) else None
    permission = data.get("viewerPermission") if isinstance(data, dict) else None
    slug = slug if isinstance(slug, str) and _REPO_SLUG.fullmatch(slug) else ""
    permission = permission if isinstance(permission, str) else ""
    if not slug or not permission:
        return slug, permission, "gh returned no usable repository or permission"
    return slug, permission, ""


def _pushers(slug: str, cwd: Path) -> tuple[tuple[str, ...], str]:
    if not slug:
        return (), "the repository name could not be read"
    out, cause = _gh_stdout(
        [
            "api",
            "--paginate",
            f"repos/{slug}/collaborators?per_page=100",
            "--jq",
            _PUSHERS_JQ,
        ],
        cwd,
    )
    if out is None:
        return (), cause
    logins = tuple(line.strip() for line in out.splitlines() if line.strip())
    return logins, "" if logins else "gh listed no collaborator with push access"


def _armed_prs(cwd: Path) -> tuple[tuple[int, ...], str]:
    out, cause = _gh_stdout(["pr", "list", "--json", "number,autoMergeRequest"], cwd)
    if out is None:
        return (), cause
    rows = _parse_json(out)
    if not isinstance(rows, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get("number"), int)
        and "autoMergeRequest" in row
        for row in rows
    ):
        return (), "gh returned an unexpected pull request list"
    return tuple(row["number"] for row in rows if row["autoMergeRequest"]), ""


def check_merge_handoff(cwd: Path) -> MergeHandoff:
    """Read who can merge and whether auto-merge is off, for ``auto_merge: true``.

    Three read-only gh calls in *cwd*. Setup writes ``true`` only when both facts
    were read (ADR-0026: opting in is a separate, verified decision).
    """
    slug, permission, viewer_cause = _viewer(cwd)
    pushers, pushers_cause = _pushers(slug, cwd)
    armed, armed_cause = _armed_prs(cwd)
    facts = (
        ("who can merge: viewer permission", viewer_cause),
        ("who can merge: collaborators with push", pushers_cause),
        ("whether auto-merge is off for the PR", armed_cause),
    )
    return MergeHandoff(
        permission=permission,
        pushers=pushers,
        armed=armed,
        missing=tuple(f"{fact} ({cause})" for fact, cause in facts if cause),
    )
