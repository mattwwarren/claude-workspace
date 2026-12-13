"""Opt-in provenance for a native loop round. Never used by confirmation."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import replace
from typing import TYPE_CHECKING

import cw.config
from cw._git import run_git
from cw.continuity_config import authority_config
from cw.exceptions import CwError
from cw.models import CLAUDE_NATIVE_BACKEND, TicketTask, resolve_feature_branch
from cw.review_convergence import ConvergenceLedger, next_action
from cw.review_retry import retry_brief
from cw.review_workspace._constants import _ACTIVE_DIR, _ACTIVE_MARKER, _LOCK_PATH
from cw.review_workspace._lock import _workspace_lock
from cw.review_workspace._manifest import _load_transaction, _manifest_path
from cw.review_workspace._marker import (
    _change_marker,
    _documents,
    _parse_marker,
    _reprompted_roles,
    _verify_bundle,
)
from cw.review_workspace._primitives import _error, _kind, _read_object, _role_slug
from cw.ticket_snapshot import read as read_snapshot
from cw.ticket_snapshot import render_context

if TYPE_CHECKING:
    from pathlib import Path

    from cw.review_workspace._models import _Marker


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _instruction_digests(root: Path) -> dict[str, str]:
    """Include untracked local instructions and the durable round inputs."""
    files = [
        root / name
        for name in (
            ".claude/CLAUDE.md",
            ".claude/settings.json",
            ".claude/settings.local.json",
            ".claude/project-config.yaml",
            ".claude/commands/auto-dev-review.md",
            ".cw/plan.md",
            ".cw/review-basis.json",
            ".claude/commands/auto-dev-review-appendix.md",
            ".cw/review-convergence.json",
            ".cw/diff-base.json",
        )
    ]
    # Bind repository instructions, including untracked root Markdown.
    # Only digests enter provenance. No content is passed to a prompt.
    files.extend(path for path in root.iterdir() if path.suffix == ".md")
    for directory in (root / ".claude/agents", root / ".claude/rules"):
        if _kind(directory) == "absent":
            continue
        if _kind(directory) != "directory":
            msg = "review instructions cannot be verified"
            raise _error(msg)
        for base, _dirs, names in directory.walk(on_error=_raise_io):
            files.extend(base / name for name in names)
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in files
        if _regular_input(path)
    }


def _raise_io(exc: OSError) -> None:
    raise exc


def _regular_input(path: Path) -> bool:
    kind = _kind(path)
    if kind not in {"file", "absent"}:
        msg = "review input is not a regular file"
        raise _error(msg)
    return kind == "file"


def _git(args: list[str], *, cwd: Path) -> str:
    return run_git(
        args, cwd=cwd, timeout=10, capture_output=True, check=True
    ).stdout.strip()


def _ticket_digest(root: Path, client: str, ticket: str) -> str | None:
    """Re-fetches can have new store keys. Compare the verified content instead."""
    path = root / ".cw/context.json"
    if _kind(path) == "absent":
        return None
    context = _read_object(path, "review ticket context")
    digest = context.get("snapshot_digest")
    if context.get("ticket_id") != ticket or not isinstance(digest, str):
        msg = "missing or foreign ticket snapshot"
        raise _error(msg)
    snapshot = read_snapshot(
        TicketTask(ticket_id=ticket, client=client, snapshot_digest=digest)
    )
    context["materialized_by_session"] = None
    if snapshot is None or context != render_context(
        snapshot, digest, materialized_by_session=None
    ):
        msg = "ticket rendering does not match its snapshot"
        raise _error(msg)
    # Include trust evidence (e.g. author conflicts) absent from the rendering.
    return _digest(snapshot.model_dump(mode="json", exclude={"fetched_at"}))


def _context_digest(
    root: Path, client: str, ticket: str, default: str, branch: str
) -> tuple[str | None, str]:
    path = root / ".claude/cw-context.json"
    if _kind(path) == "absent":
        return None, ""
    context = _read_object(path, "review worker context")
    queue = context.get("queue_metadata")
    worker = context.pop("session_id", None)
    if (
        context.get("ticket_id") != ticket
        or context.get("client") != client
        or context.get("base_branch") != default
        or context.get("worktree_path") != str(root)
        or not isinstance(worker, str)
        or not worker
        or not isinstance(queue, dict)
        or queue.get("branch") not in (None, branch)
    ):
        msg = "review worker context mismatch"
        raise _error(msg)
    # Per-attempt hook telemetry and routing flags are not review inputs.
    # Keep the actual ticket, decisions, resolutions, permissions, and every
    # unknown field. Bind worker identity separately across a granted retry.
    for key in (
        "agent_spawn_stamp",
        "busy_wait_guard",
        "park_comment_marker",
        "staged_emit_result",
        "session_name",
        "stage_started_at",
        "attempt",
    ):
        context.pop(key, None)
    queue.pop("pending_operator_comment", None)
    world = context.get("world_state_snapshot")
    if isinstance(world, dict):
        world.pop("prior_attempts_summary", None)
    return _digest(context), _digest(worker)


def _verify_scope(root: Path, head: str, basis: str, clean: bool) -> None:
    path = root / ".cw/review-basis.json"
    if not clean and _kind(path) == "absent":
        return
    report = _read_object(path, "review basis")
    if (
        report.get("mode") != "full"
        or report.get("head") != head
        or report.get("diff_base") != basis
        or report.get("next_action") != "loop_round"
    ):
        msg = "review recovery requires a matching full loop basis"
        raise _error(msg)


def _round_inputs(root: Path, client: str, marker: _Marker) -> dict[str, str]:
    config = cw.config.get_effective_client(client)
    if config.review.engine or "Repo Review Engine" in marker.roles:
        msg = "engine reviews cannot reuse native reviewer returns"
        raise _error(msg)
    # stays on client.default_branch: alternate-base recovery is unsupported
    default_branch = config.default_branch
    repo = config.repo_path or config.workspace_path
    common = ["rev-parse", "--path-format=absolute", "--git-common-dir"]
    if (
        _git(common, cwd=root) != _git(common, cwd=repo)
        or _git(["rev-parse", "--show-toplevel"], cwd=root) != str(root)
        or _git(["diff", "--no-ext-diff", "--name-only", "HEAD"], cwd=root)
    ):
        msg = "unverified or dirty review checkout"
        raise _error(msg)
    head = _git(["rev-parse", "HEAD"], cwd=root)
    base = _git(
        [
            "rev-parse",
            "--verify",
            f"refs/remotes/origin/{default_branch}^{{commit}}",
        ],
        cwd=root,
    )
    basis = _git(["merge-base", base, head], cwd=root)
    branch = _git(["symbolic-ref", "--short", "HEAD"], cwd=root)
    remote = _git(
        ["rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}"], cwd=root
    )
    if (
        head != remote
        or branch == default_branch
        or branch != resolve_feature_branch(marker.ticket, config)
    ):
        msg = "review branch is not pinned to the tracked feature head"
        raise _error(msg)
    context, worker = _context_digest(
        root, client, marker.ticket, default_branch, branch
    )
    files = _instruction_digests(root)
    _verify_scope(
        root,
        head,
        basis,
        config.review.convergence == "clean" or ".cw/review-convergence.json" in files,
    )
    if (
        config.review.convergence == "clean"
        and ".cw/review-convergence.json" not in files
    ):
        msg = "clean review requires a ledger"
        raise _error(msg)
    if ".cw/review-convergence.json" in files:
        ledger = ConvergenceLedger.model_validate_json(
            (root / ".cw/review-convergence.json").read_bytes()
        )
        expected = {
            "ticket_id": marker.ticket,
            "diff_base": basis,
            "status": "in_progress",
            "loop_backend": CLAUDE_NATIVE_BACKEND,
        }
        if (
            ledger.model_dump(include=set(expected)) != expected
            or next_action(ledger, head_sha=head) != "loop_round"
        ):
            msg = "not an active matching native review loop"
            raise _error(msg)
    fingerprint = _digest(
        [
            "native-loop-v1",
            marker.ticket,
            marker.round_id,
            list(marker.roles),
            client,
            config.model_dump(mode="json"),
            authority_config(),
            context,
            _ticket_digest(root, client, marker.ticket),
            branch,
            base,
            files,
            str(root),
        ]
    )
    return {"head": head, "basis": basis, "fingerprint": fingerprint, "worker": worker}


def _binding(root: Path, client: str, marker: _Marker) -> dict[str, str]:
    try:
        return _round_inputs(root, client, marker)
    except (OSError, subprocess.SubprocessError, ValueError, CwError) as exc:
        msg = "cannot verify native review inputs"
        raise _error(msg) from exc


def _bind_round(root: Path, marker: _Marker, client: str | None) -> _Marker:
    if client is None:
        return marker
    binding = _binding(root, client, marker)
    return replace(
        marker,
        raw={
            **marker.raw,
            "review_inputs": binding,
            "review_client": client,
            "returns": {},
        },
    )


def _record_digest(marker: _Marker, role: str, content: str) -> _Marker:
    if "review_inputs" not in marker.raw:
        return marker
    returns = marker.raw.get("returns")
    if not isinstance(returns, dict):
        msg = "review return provenance is missing"
        raise _error(msg)
    digests = {**returns, role: hashlib.sha256(content.encode()).hexdigest()}
    return replace(marker, raw={**marker.raw, "returns": digests})


def _check_inputs(root: Path, marker: _Marker, client: str) -> dict[str, str]:
    if marker.raw.get("review_client") != client:
        msg = "unbound or mismatched reviewer scope"
        raise _error(msg)
    inputs = _binding(root, client, marker)
    expected = marker.raw.get("review_inputs")
    # Only an outstanding, explicitly authorized retry can transfer. The
    # queue guard verifies the new worker before the one-shot claim, which
    # pins that worker for all subsequent returns.
    if (
        isinstance(expected, dict)
        and "protocol_retry" in marker.raw
        and "retry_claimed" not in marker.raw
    ):
        expected = {**expected, "worker": inputs["worker"]}
    if expected != inputs:
        msg = "review inputs changed"
        raise _error(msg)
    returns = {
        role: hashlib.sha256(
            (root / _ACTIVE_DIR / f"{_role_slug(role)}.json").read_bytes()
        ).hexdigest()
        for role, status in marker.roles.items()
        if status == "completed"
    }
    if marker.raw.get("returns") != returns:
        msg = "review returns changed"
        raise _error(msg)
    return inputs


def _view(root: Path, marker: _Marker, inputs: dict[str, str]) -> dict[str, object]:
    docs = _documents(root / _ACTIVE_DIR, marker)
    if any(doc.status != "ok" for doc in docs.values()):
        msg = "degraded reviewer"
        raise _error(msg)
    pending = [role for role, state in marker.roles.items() if state == "pending"]
    failures = marker.failures
    retried = "protocol_retry" in marker.raw
    brief = None
    if retried and pending:
        prior = marker.raw["protocol_retry"]
        if (
            not isinstance(prior, dict)
            or pending != [prior.get("role")]
            or marker.status != "in_progress"
            or failures
        ):
            msg = "ambiguous reviewer retry"
            raise _error(msg)
        brief = retry_brief(
            role=pending[0],
            head=inputs["head"],
            basis=inputs["basis"],
            completed_roles=tuple(docs),
        )
    retry = None
    if (
        marker.status == "in_progress"
        and not retried
        and not pending
        and len(failures) == 1
        and failures[0].reason in {"unparseable_response", "truncated_response"}
        and failures[0].role not in _reprompted_roles(marker)
    ):
        retry = failures[0].role
    return {
        "head": inputs["head"],
        "basis": inputs["basis"],
        "round_id": marker.round_id,
        "status": marker.status,
        "completed_roles": list(docs),
        "pending_roles": pending,
        "failed_roles": [failure.role for failure in failures],
        "retry_role": retry,
        "retry_brief": brief,
        "retry_claimed": marker.raw.get("retry_claimed") is True,
        "protocol_retry_count": int(retried),
        "uncertainty": None,
        "revision": _digest(marker.raw),
    }


def _verified_marker(root: Path, ticket: str) -> _Marker:
    path = root / _ACTIVE_MARKER
    marker = _parse_marker(path)
    manifest = root / _manifest_path(marker.ticket, marker.round_id)
    if _load_transaction(root, manifest).phase != "committed":
        msg = "uncommitted review workspace"
        raise _error(msg)
    return _verify_bundle(root / _ACTIVE_DIR, path, (ticket, marker.round_id))


def inspect_review(worktree: Path, *, ticket: str, client: str) -> dict[str, object]:
    """Project only attributable role evidence. No reconciliation or lock creation."""
    try:
        root = worktree.resolve()
        if _kind(root / ".cw") != "directory" or _kind(root / _LOCK_PATH) != "file":
            msg = "missing review workspace"
            raise _error(msg)
        with _workspace_lock(root):
            marker = _verified_marker(root, ticket)
            return _view(root, marker, _check_inputs(root, marker, client))
    except (CwError, ValueError, OSError, RuntimeError):
        return {
            "head": None,
            "basis": None,
            "round_id": None,
            "status": None,
            "completed_roles": [],
            "pending_roles": [],
            "failed_roles": [],
            "retry_role": None,
            "retry_brief": None,
            "retry_claimed": False,
            "protocol_retry_count": None,
            "uncertainty": "unverified_review",
            "revision": None,
        }


def _grant_retry(
    root: Path, *, ticket: str, client: str, role: str, revision: str
) -> tuple[_Marker, str]:
    marker = _verified_marker(root, ticket)
    inputs = _check_inputs(root, marker, client)
    view = _view(root, marker, inputs)
    if not role or view["retry_role"] != role or view["revision"] != revision:
        msg = "stale or ineligible reviewer retry"
        raise _error(msg)
    brief = retry_brief(
        role=role,
        head=str(view["head"]),
        basis=str(view["basis"]),
        completed_roles=tuple(_documents(root / _ACTIVE_DIR, marker)),
    )
    updated = _change_marker(
        marker,
        roles={**marker.roles, role: "pending"},
        failures=(),
        friction=(*marker.friction, f"reviewer_reprompted: {role} (protocol_retry)"),
    )
    updated = replace(
        updated,
        raw={
            **marker.raw,
            "protocol_retry": marker.failures[0].model_dump(mode="json"),
        },
    )
    return updated, brief


def _claim_retry(
    root: Path, client: str, ticket: str, round_id: str
) -> tuple[_Marker, str]:
    marker = _verified_marker(root, ticket)
    inputs = _check_inputs(root, marker, client)
    view = _view(root, marker, inputs)
    brief = view["retry_brief"]
    if (
        marker.round_id != round_id
        or "retry_claimed" in marker.raw
        or not isinstance(brief, str)
    ):
        msg = "review retry is absent, stale or already claimed"
        raise _error(msg)
    return replace(
        marker, raw={**marker.raw, "retry_claimed": True, "review_inputs": inputs}
    ), brief
