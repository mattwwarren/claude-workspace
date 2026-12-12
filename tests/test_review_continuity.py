"""Synthetic native loop handoff. No provider, transcript or session required."""

from __future__ import annotations

import json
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
    finish_workspace,
    initialize_workspace,
    inspect_review,
    reconcile_workspace,
    record_document,
    record_failure,
    record_reprompt,
    retry_role,
)
from tests._git_sandbox import git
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
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "commit", "--allow-empty", "-m", "base")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "switch", "-c", "dev/1")
    git(root, "commit", "--allow-empty", "-m", "change")
    git(root, "update-ref", "refs/remotes/origin/dev/1", "HEAD")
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
    git(review_root, "update-ref", "refs/remotes/origin/dev/1", "HEAD^")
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
        "queue_metadata": {"branch": "dev/1"},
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
