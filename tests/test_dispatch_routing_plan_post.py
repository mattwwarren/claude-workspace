"""``cw.dispatch.routing.plan_post``: a PLAN park whose text is not on the ticket.

A codex PLAN session posts its own plan (#4601). When it could not, or when cw
parked for a ledger decision no turn posts, the attention event's breadcrumb is
where the reader learns of it.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw.config import load_clients
from cw.dispatch.routing import apply_staged_decision
from cw.dispatch.routing.plan_post import (
    approval_breadcrumbs,
    decision_park_breadcrumbs,
)
from cw.events import read_events
from cw.models import OrchestratorEventType, QueueItemStatus, Stage
from cw.plan_review import DECISION_PARK_UNPOSTED_PREFIX
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.session_seeding import _make_ticket_task

if TYPE_CHECKING:
    from cw.models import ClientConfig, TicketTask

_CLIENT = "acme"
_TICKET = "T-7"
_TREE = "/trees/seven"
_MISSING = f"plan is not on the ticket: {_TREE}/.cw/plan-draft.md"
_FAILED: dict[str, object] = {"post_failure_reason": "network unreachable"}
_POSTED: dict[str, object] = {"posted_comment_ids": ["c1"]}
_UNPOSTED = f"{DECISION_PARK_UNPOSTED_PREFIX}2"
_PRINT_IT = (
    "the decision park is not on the ticket: print it with `cw plan-comment "
    f"{_TICKET} -c {_CLIENT} --decision-park`, then post it"
)


def _clients(tmp_path: Path, backend: str | None = "codex") -> dict[str, ClientConfig]:
    stages = {} if backend is None else dict.fromkeys(("plan", "impl"), backend)
    executors = {stage: {"backend": name} for stage, name in stages.items()}
    extra: dict[str, object] = {"pipeline": {"executors": executors}}
    write_clients_yaml(
        ClientSpec(_CLIENT, tmp_path / "ws", extra=extra), ensure_workspaces=True
    )
    return load_clients()


def _task(**overrides: object) -> TicketTask:
    fields: dict[str, object] = {
        "ticket_id": _TICKET,
        "client": _CLIENT,
        "stage": Stage.PLAN,
        "status": QueueItemStatus.RUNNING,
        "session_id": "sess-7",
        **overrides,
    }
    return _make_ticket_task(**fields)


def _asked(**fields: object) -> dict[str, object]:
    return {
        "status": "plan_pending_approval",
        "worktree_path": _TREE,
        "posted_comment_ids": [],
        "post_failure_reason": None,
        **fields,
    }


@pytest.mark.parametrize("backend", ["codex", None])
def test_a_failed_post_is_named_on_any_backend(
    tmp_path: Path, backend: str | None
) -> None:
    clients = _clients(tmp_path, backend)
    result = _asked(**_POSTED, **_FAILED)
    assert approval_breadcrumbs(_task(), result, clients) == _MISSING


def test_a_failed_post_needs_no_known_client() -> None:
    assert approval_breadcrumbs(_task(), _asked(**_FAILED), {}) == _MISSING


@pytest.mark.parametrize(
    ("backend", "stage", "reported", "expected"),
    [
        ("codex", Stage.PLAN, {}, _MISSING),
        ("codex", Stage.PLAN, _POSTED, ""),
        ("codex", Stage.IMPL, {}, ""),
        (None, Stage.PLAN, {}, ""),
    ],
    ids=["codex-silent", "codex-posted", "codex-other-stage", "claude-silent"],
)
def test_only_a_codex_plan_turn_must_name_its_comment(
    tmp_path: Path,
    backend: str | None,
    stage: Stage,
    reported: dict[str, object],
    expected: str,
) -> None:
    clients = _clients(tmp_path, backend)
    task = _task(stage=stage)
    assert approval_breadcrumbs(task, _asked(**reported), clients) == expected


@pytest.mark.parametrize(
    "result",
    [
        None,
        {},
        _asked(status="ambiguities_pending_resolution", **_FAILED),
        _asked(status="review_pending_approval", **_FAILED),
        _asked(status="stage_complete", **_FAILED),
    ],
)
def test_other_results_say_nothing(
    tmp_path: Path, result: dict[str, object] | None
) -> None:
    assert approval_breadcrumbs(_task(), result, _clients(tmp_path)) == ""


def test_an_unknown_client_with_no_failure_says_nothing() -> None:
    assert approval_breadcrumbs(_task(), _asked(), {}) == ""


@pytest.mark.parametrize(
    ("row_tree", "expected"),
    [(Path("/trees/row"), "/trees/row/.cw/plan-draft.md"), (None, ".cw/plan-draft.md")],
)
def test_the_path_falls_back_to_the_row_then_to_the_relative_one(
    row_tree: Path | None, expected: str
) -> None:
    result = _asked(worktree_path=None, **_FAILED)
    found = approval_breadcrumbs(_task(worktree_path=row_tree), result, {})
    assert found == f"plan is not on the ticket: {expected}"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"friction_highlights": ["other", _UNPOSTED]}, _PRINT_IT),
        ({"friction_highlights": ["other"]}, ""),
        ({"friction_highlights": None}, ""),
        ({}, ""),
        (None, ""),
    ],
)
def test_an_unposted_decision_park_names_the_command_that_prints_it(
    result: dict[str, object] | None, expected: str
) -> None:
    assert decision_park_breadcrumbs(_task(), result) == expected


# --- through the rule table ---------------------------------------------------


def _routed(tmp_path: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Route *result* for a codex PLAN row; its one attention payload."""
    result = {"stage_reached": "stage1_plan", "scope": {"tier": "large"}, **result}
    task = _task()
    assert apply_staged_decision(task, result["status"], result, _clients(tmp_path))
    assert task.status == QueueItemStatus.BLOCKED_ON_USER
    (event,) = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    return event.payload


@pytest.mark.parametrize(("friction", "expected"), [([_UNPOSTED], _PRINT_IT), ([], "")])
def test_the_plan_parked_event_carries_the_decision_breadcrumb(
    tmp_path: Path, friction: list[str], expected: str
) -> None:
    payload = _routed(
        tmp_path,
        {"status": "ambiguities_pending_resolution", "friction_highlights": friction},
    )
    assert payload["paused_status"] == "plan_parked"
    assert payload["breadcrumbs"] == expected


@pytest.mark.parametrize(("report", "expected"), [(_FAILED, _MISSING), (_POSTED, "")])
def test_the_approval_event_carries_the_post_breadcrumb(
    tmp_path: Path, report: dict[str, object], expected: str
) -> None:
    payload = _routed(tmp_path, _asked(**report))
    assert payload["paused_status"] == "approval_gate"
    assert payload["breadcrumbs"] == expected
