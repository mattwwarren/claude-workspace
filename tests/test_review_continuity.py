"""Synthetic native loop handoff. No provider, transcript or session required."""

from __future__ import annotations

import contextlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

import cw.config
from cw.cli import main
from cw.exceptions import CwError
from cw.models import ClientConfig
from cw.models.worker_profile import WorkerProfile
from cw.review_convergence import ConvergenceLedger
from cw.review_findings import ReviewerRunFailure
from cw.review_workspace import (
    _rounds,
    finish_workspace,
    initialize_workspace,
    inspect_review,
    reconcile_workspace,
    record_document,
    record_failure,
    record_reprompt,
    retry_role,
)
from cw.ticket_snapshot import render_context, write_context_json, write_snapshot
from tests._git_sandbox import git
from tests._shared.ticket_context import make_snapshot
from tests.test_review_workspace import _document, _marker

if TYPE_CHECKING:
    from pathlib import Path

_ROLES = ("Code", "API", "Security", "Data", "Architecture", "Performance")
_TICKET = "T-1"
_CLIENT = "demo"


def _fail(root: Path, reason: str = "unparseable_response") -> None:
    record_failure(
        root,
        role=_ROLES[-1],
        failure=ReviewerRunFailure(
            role=_ROLES[-1], reason=reason, detail="private failure"
        ),
    )


def _view(root: Path) -> dict[str, object]:
    return inspect_review(root, client=_CLIENT, ticket=_TICKET)


@pytest.fixture
def review_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Queue ownership is exercised with the real guard in test_operator_continuity.
    monkeypatch.setattr(_rounds, "claim_guard", lambda *_args: contextlib.nullcontext())
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "commit", "--allow-empty", "-m", "base")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "switch", "-c", "dev/T-1")
    git(root, "commit", "--allow-empty", "-m", "change")
    git(root, "update-ref", "refs/remotes/origin/dev/T-1", "HEAD")
    config = ClientConfig(name=_CLIENT, workspace_path=root)
    monkeypatch.setattr(cw.config, "get_effective_client", lambda _name: config)
    command = [
        "review",
        "workspace",
        "init",
        "--ticket",
        _TICKET,
        "--client",
        _CLIENT,
        "--round-id",
        "r1",
        "--worktree",
        str(root),
    ]
    for role in _ROLES:
        command.extend(["--role", role])
    result = CliRunner().invoke(main, command)
    assert result.exit_code == 0, result.output
    for role in _ROLES[:-1]:
        record_document(root, role=role, content=_document(role))
    return root


def test_one_retry_reuses_peers_and_preserves_failure(review_root: Path) -> None:
    root = review_root
    _fail(root)
    assert not reconcile_workspace(root).pending_roles
    before = _marker(root)
    view = _view(root)
    assert _marker(root) == before
    assert "private" not in json.dumps(view)
    assert view["retry_role"] == "Performance"
    assert view["failed_roles"] == ["Performance"]
    assert set(view["completed_roles"]) == set(_ROLES[:-1])
    assert view["head"] == git(root, "rev-parse", "HEAD")
    assert view["basis"] == git(root, "rev-parse", "HEAD^")
    revision = str(view["revision"])
    with pytest.raises(CwError, match="failures"):
        finish_workspace(root, status="completed")
    result = retry_role(
        root, ticket=_TICKET, client=_CLIENT, role="Performance", revision=revision
    )
    assert result.pending_roles == ("Performance",)
    assert result.retry_brief
    assert "Performance" in result.retry_brief
    assert _view(root)["retry_brief"] == result.retry_brief
    with pytest.raises(CwError, match="same client"):
        initialize_workspace(root, ticket=_TICKET, round_id="r2", roles=_ROLES)
    assert _marker(root)["protocol_retry"] == before["failed_reviewers"][0]
    with pytest.raises(CwError, match="pending"):
        finish_workspace(root, status="completed")
    with pytest.raises(CwError, match="stale"):
        retry_role(
            root, ticket=_TICKET, client=_CLIENT, role="Performance", revision=revision
        )
    with pytest.raises(CwError, match="claim"):
        record_document(root, role="Performance", content=_document("Performance"))
    with pytest.raises(CwError, match="stale"):
        reconcile_workspace(root, claim_retry=(_CLIENT, _TICKET, "wrong"))
    args = [
        "review",
        "workspace",
        "reconcile",
        "--claim-retry",
        "--ticket",
        _TICKET,
        "--client",
        _CLIENT,
        "--round-id",
        "r1",
        "--worktree",
        str(root),
    ]
    claim = CliRunner().invoke(main, args)
    assert claim.exit_code == 0, claim.output
    assert json.loads(claim.output)["retry_brief"] == result.retry_brief
    assert _view(root)["retry_claimed"]
    assert not record_reprompt(root, role="Performance")[1]
    assert CliRunner().invoke(main, args).exit_code != 0
    record_document(root, role="Performance", content=_document("Performance"))
    finish_workspace(root, status="completed")
    assert _view(root)["protocol_retry_count"] == 1
    assert _view(root)["retry_role"] is None


@pytest.mark.parametrize(
    "change",
    [
        "head",
        "base",
        "permissions",
        "policy",
        "role",
        "artifact",
        "missing",
        "ledger",
        "instructions",
    ],
)
def test_retry_requires_exact_inputs(review_root: Path, change: str) -> None:
    root = review_root
    _fail(root)
    revision = str(_view(root)["revision"])
    if change == "head":
        git(root, "commit", "--allow-empty", "-m", "new")
    elif change == "base":
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    elif change == "permissions":
        cw.config.get_effective_client(_CLIENT).worker_profile = WorkerProfile(
            extra_plugins=["new"]
        )
    elif change == "instructions":
        (root / "AGENTS.md").write_text("changed repo constraints")
    elif change == "ledger":
        (root / ".cw/review-convergence.json").write_text("{}")
    elif change in ("policy", "role"):
        path = root / (
            ".claude/project-config.yaml"
            if change == "policy"
            else ".claude/agents/code.md"
        )
        path.parent.mkdir(parents=True)
        path.write_text("changed")
    else:
        artifact = root / ".cw/review-findings/code.json"
        if change == "missing":
            artifact.unlink()
        else:
            artifact.write_text(_document("Code") + "\n")
    marker = _marker(root)
    assert _view(root)["uncertainty"]
    with pytest.raises(CwError):
        retry_role(
            root, ticket=_TICKET, client=_CLIENT, role="Performance", revision=revision
        )
    assert _marker(root) == marker


def test_foreign_terminal_or_failed_again(review_root: Path) -> None:
    root = review_root
    _fail(root, "truncated_response")
    assert inspect_review(root, ticket="T-2", client=_CLIENT)["uncertainty"]
    assert inspect_review(root, ticket=_TICKET, client="other")["uncertainty"]
    revision = str(_view(root)["revision"])
    with pytest.raises(CwError):
        retry_role(
            root, ticket=_TICKET, client="other", role="Performance", revision=revision
        )
    retry_role(
        root, ticket=_TICKET, client=_CLIENT, role="Performance", revision=revision
    )
    reconcile_workspace(root, claim_retry=(_CLIENT, _TICKET, "r1"))
    _fail(root)
    assert _view(root)["retry_role"] is None
    finish_workspace(root, status="failed")
    assert _view(root)["retry_role"] is None


def test_no_inference_from_legacy_or_missing(tmp_path: Path) -> None:
    assert _view(tmp_path)["uncertainty"]
    assert not (tmp_path / ".cw").exists()
    initialize_workspace(tmp_path, ticket=_TICKET, round_id="r1", roles=["Performance"])
    _fail(tmp_path)
    assert _view(tmp_path)["uncertainty"]
    assert not _view(tmp_path)["retry_role"]


def test_refuse_confirmation_even_with_explicit_binding(review_root: Path) -> None:
    root = review_root
    _fail(root)
    finish_workspace(root, status="failed")
    head = git(root, "rev-parse", "HEAD")
    base = git(root, "rev-parse", "HEAD^")
    ledger = ConvergenceLedger(
        ticket_id=_TICKET,
        fork_point=base,
        diff_base=base,
        max_cycles=3,
        loop_backend="claude-native",
        confirm_backend="codex",
        checkpoint_3a_sha=head,
        status="awaiting_confirm",
        awaiting_confirm_sha=head,
    )
    (root / ".cw/review-convergence.json").write_text(ledger.model_dump_json())
    (root / ".cw/review-basis.json").write_text(
        json.dumps(
            {
                "mode": "full",
                "head": head,
                "diff_base": base,
                "next_action": "loop_round",
            }
        )
    )
    before = _marker(root)
    with pytest.raises(CwError, match="verify"):
        initialize_workspace(
            root, ticket=_TICKET, round_id="r2", client=_CLIENT, roles=_ROLES
        )
    assert _marker(root) == before


def test_missing_tracking_ref_during_claim(review_root: Path) -> None:
    root = review_root
    _fail(root)
    retry_role(
        root,
        ticket=_TICKET,
        client=_CLIENT,
        role="Performance",
        revision=str(_view(root)["revision"]),
    )
    before = _marker(root)
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    assert _view(root)["uncertainty"]
    with pytest.raises(CwError, match="verify"):
        reconcile_workspace(root, claim_retry=(_CLIENT, _TICKET, "r1"))
    assert _marker(root) == before


def test_frame_missing_reprompt_cannot_get_another_retry(review_root: Path) -> None:
    assert record_reprompt(review_root, role="Performance")[1]
    _fail(review_root)
    assert _view(review_root)["retry_role"] is None


def test_feature_tracking_tip_must_match(review_root: Path) -> None:
    _fail(review_root)
    git(review_root, "update-ref", "refs/remotes/origin/dev/T-1", "HEAD^")
    assert _view(review_root)["uncertainty"]


def test_hook_updates_survive_but_worker_replacement_does_not(
    review_root: Path,
) -> None:
    root = review_root
    _fail(root)
    finish_workspace(root, status="failed")
    path = root / ".claude/cw-context.json"
    path.parent.mkdir(exist_ok=True)
    ctx = {
        "session_id": "worker-1",
        "ticket_id": _TICKET,
        "client": _CLIENT,
        "worktree_path": str(root),
        "base_branch": "main",
        "queue_metadata": {"branch": "dev/T-1"},
    }
    path.write_text(json.dumps(ctx))
    initialize_workspace(
        root, ticket=_TICKET, round_id="r2", client=_CLIENT, roles=["Performance"]
    )
    _fail(root)
    path.write_text(json.dumps({**ctx, "busy_wait_guard": {"count": 1}}))
    assert _view(root)["retry_role"] == "Performance"
    path.write_text(json.dumps({**ctx, "session_id": "worker-2"}))
    assert _view(root)["uncertainty"]


@pytest.mark.parametrize(
    "change", ["same", "scope", "permissions", "ticket", "trust", "tampered"]
)
def test_claim_transfer_requires_equivalent_inputs(
    review_root: Path, change: str
) -> None:
    root = review_root
    _fail(root)
    finish_workspace(root, status="failed")
    path = root / ".claude/cw-context.json"
    path.parent.mkdir(exist_ok=True)
    ctx = {
        "session_id": "worker-1",
        "session_name": "first",
        "stage_started_at": "start",
        "attempt": 1,
        "ticket_id": _TICKET,
        "client": _CLIENT,
        "worktree_path": str(root),
        "base_branch": "main",
        "lane": "primary",
        "bindings_block": "original constraints",
        "world_state_snapshot": {"prior_attempts_summary": []},
        "queue_metadata": {"branch": "dev/T-1", "pending_operator_comment": False},
    }
    path.write_text(json.dumps(ctx))
    snapshot = make_snapshot(client=_CLIENT, ticket_id=_TICKET)
    write_context_json(
        root,
        render_context(
            snapshot, write_snapshot(snapshot), materialized_by_session="worker-1"
        ),
    )
    initialize_workspace(
        root, ticket=_TICKET, round_id="r2", client=_CLIENT, roles=["Performance"]
    )
    _fail(root)
    path.write_text(json.dumps({**ctx, "staged_emit_result": True}))
    retry_role(
        root,
        ticket=_TICKET,
        client=_CLIENT,
        role="Performance",
        revision=str(_view(root)["revision"]),
    )
    ctx.update(
        session_id="worker-2",
        session_name="second",
        stage_started_at="resume",
        attempt=2,
        world_state_snapshot={"prior_attempts_summary": [{"status": "blocked"}]},
        queue_metadata={"branch": "dev/T-1", "pending_operator_comment": True},
    )
    if change == "scope":
        ctx["bindings_block"] = "new instructions"
    if change == "permissions":
        ctx["lane"] = "other"
    path.write_text(json.dumps(ctx))
    snapshot.fetched_at += timedelta(minutes=1)
    if change == "ticket":
        snapshot.body = "changed ticket"
    if change == "trust":
        snapshot.comments[0].author_conflict = True
    rendered = render_context(
        snapshot, write_snapshot(snapshot), materialized_by_session="worker-2"
    )
    if change == "tampered":
        rendered["ticket_body"] = "untrusted"
    write_context_json(root, rendered)
    claim = (_CLIENT, _TICKET, "r2")
    if change != "same":
        with pytest.raises(CwError):
            reconcile_workspace(root, claim_retry=claim)
        assert "retry_claimed" not in _marker(root)
        return
    resumed = initialize_workspace(
        root, ticket=_TICKET, round_id="r3", roles=["Performance"], client=_CLIENT
    )
    assert resumed.round_id == "r2"
    assert reconcile_workspace(root, claim_retry=claim).pending_roles == (
        "Performance",
    )
    assert _view(root)["retry_claimed"]
    path.write_text(json.dumps({**ctx, "session_id": "worker-3"}))
    with pytest.raises(CwError, match="inputs changed"):
        record_document(root, role="Performance", content=_document("Performance"))


def test_tracked_but_foreign_feature_branch_is_not_reusable(review_root: Path) -> None:
    _fail(review_root)
    git(review_root, "switch", "-c", "dev/foreign")
    git(review_root, "update-ref", "refs/remotes/origin/dev/foreign", "HEAD")
    assert _view(review_root)["uncertainty"] == "unverified_review"
