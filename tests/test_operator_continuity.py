"""A simulated chat handoff driven by durable events and explicit actions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.config import load_state, save_state
from cw.continuity_config import recovery_instructions
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.exceptions import CwError
from cw.models import (
    CwState,
    QueueItemStatus,
    Session,
    SessionPurpose,
    SessionStatus,
    Stage,
)
from cw.operator_continuity import Operator
from cw.review_findings import ReviewerRunFailure
from cw.review_workspace import (
    initialize_workspace,
    reconcile_workspace,
    record_document,
    record_failure,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._git_sandbox import git
from tests.test_review_workspace import _document

if TYPE_CHECKING:
    from pathlib import Path

_CLIENT = "demo"
_TICKET = "123"
_FIRST = "a" * 48
_SECOND = "b" * 48
_ROLES = ("Code", "API", "Data", "Security", "Architecture", "Performance")


def _enqueue(operator: Operator) -> str:
    revision = operator.view(_TICKET)["revision"]
    assert not operator.action(_TICKET, "enqueue", revision, "chat-1")["replayed"]
    assert operator.action(_TICKET, "enqueue", revision, "chat-1")["replayed"]
    return revision


@pytest.fixture
def operator(tmp_path: Path) -> Operator:
    write_clients_yaml(ClientSpec(_CLIENT, workspace_path=tmp_path))
    return Operator.grant(_CLIENT, _TICKET, _FIRST, review_recovery=True)


def _context(root: Path, session: Session) -> None:
    path = root / ".claude/cw-context.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "session_id": session.id,
                "worktree_path": str(root.resolve()),
                "ticket_id": _TICKET,
                "client": _CLIENT,
                "base_branch": "main",
                "queue_metadata": {"branch": "dev/123"},
            }
        )
    )


def _dispatch_retry(root: Path) -> None:
    store = load_dev_queue()
    (row,) = store.tasks
    assert row.status == QueueItemStatus.PENDING
    assert row.stage == Stage.REVIEW
    state = load_state()
    worker = state.sessions[0].model_copy(
        update={
            "id": "replacement",
            "status": SessionStatus.ACTIVE,
            "last_result": None,
        }
    )
    state.sessions.append(worker)
    row.session_id = worker.id
    row.status = QueueItemStatus.RUNNING
    _context(root, worker)
    save_state(state)
    save_dev_queue(store)


def _five_roles(tmp_path: Path) -> None:
    store = load_dev_queue()
    (row,) = store.tasks
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "commit", "--allow-empty", "-m", "base")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(tmp_path, "switch", "-c", "dev/123")
    git(tmp_path, "commit", "--allow-empty", "-m", "review")
    git(tmp_path, "update-ref", "refs/remotes/origin/dev/123", "HEAD")
    session = Session(
        name="worker",
        client=_CLIENT,
        purpose=SessionPurpose.REVIEW,
        stage=Stage.REVIEW,
        workspace_path=tmp_path,
        worktree_path=tmp_path,
        claude_session_id="provider-secret",
    )
    _context(tmp_path, session)
    save_state(CwState(sessions=[session]))
    row.session_id = session.id
    row.stage = Stage.REVIEW
    row.status = QueueItemStatus.RUNNING
    save_dev_queue(store)
    initialize_workspace(
        tmp_path, ticket=_TICKET, client=_CLIENT, round_id="r1", roles=_ROLES
    )
    for role in _ROLES[:-1]:
        record_document(tmp_path, role=role, content=_document(role))


def _park_failure(tmp_path: Path) -> None:
    store = load_dev_queue()
    (row,) = store.tasks
    state = load_state()
    state.sessions[0].status = SessionStatus.COMPLETED
    state.sessions[0].last_result = {
        "status": "blocked",
        "blocker": {
            "reason": "agent_block",
            "stage": "stage3_review",
            "details": "review_protocol_retry r1 Performance",
        },
    }
    save_state(state)
    record_failure(
        tmp_path,
        role="Performance",
        failure=ReviewerRunFailure(
            role="Performance", reason="unparseable_response", detail="private text"
        ),
    )
    row.status = QueueItemStatus.BLOCKED_ON_USER
    row.blocked_reason = "agent_block"
    save_dev_queue(store)


@pytest.mark.parametrize("control", ["warm", "cold", "replacement", "changed_head"])
def test_chat_handoff(
    operator: Operator, tmp_path: Path, control: str, mock_native_daemon: object
) -> None:
    # A simulated thread hands its pre-authorized ticket to the assistant.
    link = "https://example.invalid/demo/issues/123"
    assert link.rsplit("/", 1)[-1] == operator.ticket
    _enqueue(operator)
    _five_roles(tmp_path)
    messages = []

    def send(message: dict[str, str]) -> bool:
        messages.append(message)
        return True

    operator.deliver(send)
    assert not messages
    active = operator
    if control == "cold":
        active = Operator(_CLIENT, _TICKET, _FIRST)
    elif control != "warm":
        active = Operator.grant(_CLIENT, _TICKET, _SECOND, review_recovery=True)
        with pytest.raises(CwError, match="unauthorized"):
            operator.deliver(send)
    _park_failure(tmp_path)
    active.deliver(lambda _: False)
    active.deliver(send)
    active.deliver(send)
    (message,) = messages
    assert message["reason"] == "reviewer_protocol_failure"
    view = active.view(_TICKET)
    assert message["revision"] == view["revision"]
    assert view["actions"] == ["retry_role"]
    assert len(view["review"]["completed_roles"]) == 5
    for private in ("provider-secret", "private text", str(tmp_path), _FIRST, _SECOND):
        assert private not in json.dumps([view, message])

    def request(owner: Operator) -> dict:
        return owner.action(_TICKET, "retry_role", message["revision"], "chat-2")

    if control in {"replacement", "changed_head"}:
        with pytest.raises(CwError, match="unauthorized"):
            request(operator)
    if control == "changed_head":
        git(tmp_path, "commit", "--allow-empty", "-m", "other")
        with pytest.raises(CwError, match="stale_revision"):
            request(active)
        assert not active.view(_TICKET)["actions"]
        return
    assert "Performance" in request(active)["brief"]
    assert request(active)["replayed"]
    _dispatch_retry(tmp_path)
    assert reconcile_workspace(tmp_path).pending_roles == ("Performance",)
    assert reconcile_workspace(
        tmp_path, claim_retry=(_CLIENT, _TICKET, "r1")
    ).retry_brief
    active.deliver(send)
    assert len(messages) == 1
    record_document(tmp_path, role="Performance", content=_document("Performance"))
    assert len(active.view(_TICKET)["review"]["completed_roles"]) == 6
    # No synthetic verdict or advancement past review.
    assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING


def test_concurrent_replay(operator: Operator) -> None:
    revision = operator.view(_TICKET)["revision"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: operator.action(_TICKET, "enqueue", revision, "req"), range(2)
            )
        )
    assert sorted(r["replayed"] for r in results) == [False, True]
    assert len(load_dev_queue().tasks) == 1
    with pytest.raises(CwError, match="request_conflict"):
        operator.action(_TICKET, "retry_role", revision, "req")
    with pytest.raises(CwError, match="action_not_permitted"):
        operator.action(_TICKET, "retry_role", operator.view(_TICKET)["revision"], "r2")


def test_refusals(operator: Operator, tmp_path: Path) -> None:
    with pytest.raises(CwError, match="unauthorized"):
        operator.view("456")
    with pytest.raises(CwError, match="invalid_request"):
        operator.action(_TICKET, "approve", "", "x")
    for token in ("short", _FIRST):
        with pytest.raises(CwError, match="fresh_token_required"):
            Operator.grant(_CLIENT, _TICKET, token)
    with pytest.raises(CwError, match="ticket_scope_mismatch"):
        Operator.grant(_CLIENT, "", _SECOND)
    write_clients_yaml(
        ClientSpec(_CLIENT, workspace_path=tmp_path, default_branch="other")
    )
    with pytest.raises(CwError, match="authority_changed"):
        operator.view(_TICKET)


def test_cli(operator: Operator) -> None:
    def invoke(operation: str, *args: str) -> dict:
        result = CliRunner().invoke(
            main,
            ["dev-queue", "continuity", operation, _TICKET, "-c", _CLIENT, *args],
            env={"CW_OPERATOR_TOKEN": _SECOND},
        )
        assert result.exit_code == 0, result.output
        assert _SECOND not in result.output
        return json.loads(result.output)

    assert invoke("grant")["granted"]
    view = invoke("view")
    assert view == Operator(_CLIENT, _TICKET, _SECOND).view(_TICKET)
    assert (
        invoke("enqueue", "--request-id", "q", "--revision", view["revision"])["ticket"]
        == _TICKET
    )


def test_native_recovery_requires_explicit_grant(operator: Operator) -> None:
    _enqueue(operator)
    row = load_dev_queue().tasks[0]
    assert "--claim-retry" in recovery_instructions(row, Stage.REVIEW)
    assert "--claim-retry" not in recovery_instructions(row, Stage.IMPL)
    Operator.grant(_CLIENT, _TICKET, _SECOND)
    assert "--claim-retry" not in recovery_instructions(row, Stage.REVIEW)
    assert "--claim-retry" not in recovery_instructions(
        row.model_copy(update={"ticket_id": "456"}), Stage.REVIEW
    )


def test_no_permission_from_unrelated_blocker(
    operator: Operator, tmp_path: Path
) -> None:
    _enqueue(operator)
    _five_roles(tmp_path)
    _park_failure(tmp_path)
    state = load_state()
    state.sessions[0].last_result = None
    save_state(state)
    assert not operator.view(_TICKET)["actions"]
    state.sessions[0].client = "other"
    save_state(state)
    assert operator.view(_TICKET)["uncertainty"]
    store = load_dev_queue()
    store.tasks.append(store.tasks[0].model_copy())
    save_dev_queue(store)
    assert operator.view(_TICKET)["uncertainty"] == "multiple_rows"


def test_cold_cli_grant_survives_process_boundary(tmp_path: Path) -> None:
    config = tmp_path / "config"
    (config / "cw").mkdir(parents=True)
    (config / "cw/clients.yaml").write_text(
        f"clients:\n  demo:\n    workspace_path: {tmp_path}\n"
    )

    def run(seed: str, operation: str) -> dict:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cw",
                "dev-queue",
                "continuity",
                operation,
                _TICKET,
                "-c",
                _CLIENT,
            ],
            env={
                **os.environ,
                "HOME": str(tmp_path),
                "XDG_CONFIG_HOME": str(config),
                "XDG_DATA_HOME": str(tmp_path / "data"),
                "PYTHONHASHSEED": seed,
                "CW_OPERATOR_TOKEN": _FIRST,
            },
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert run("1", "grant")["granted"]
    assert run("2", "view") == run("3", "view")


@pytest.mark.parametrize("change", ["cancel", "revoke", "worker", "snapshot"])
def test_claim_revalidates_authority(
    operator: Operator, tmp_path: Path, change: str
) -> None:
    _enqueue(operator)
    _five_roles(tmp_path)
    _park_failure(tmp_path)
    context = tmp_path / ".claude/cw-context.json"
    original = json.loads(context.read_bytes())
    context.write_text(json.dumps({**original, "session_id": "wrong"}))
    assert not operator.view(_TICKET)["actions"]
    context.write_text(json.dumps({**original, "staged_emit_result": True}))
    revision = operator.view(_TICKET)["revision"]
    operator.action(_TICKET, "retry_role", revision, "recovery")
    _dispatch_retry(tmp_path)
    if change == "revoke":
        Operator.grant(_CLIENT, _TICKET, _SECOND, review_recovery=False)
    else:
        store = load_dev_queue()
        (row,) = store.tasks
        if change == "cancel":
            row.status = QueueItemStatus.CANCELLED
        elif change == "snapshot":
            row.snapshot_digest = "0" * 64
        else:
            row.session_id = "foreign"
        save_dev_queue(store)
    with pytest.raises(CwError, match="recovery"):
        reconcile_workspace(tmp_path, claim_retry=(_CLIENT, _TICKET, "r1"))
