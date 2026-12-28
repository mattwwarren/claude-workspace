"""Tests for ``cw.dispatch.claimed_comments`` (#4598): settling reported ids.

The gh thread is the observed envelope of ``issue_envelope_json`` with each
comment given its own URL, as GitHub does.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from cw._lock_guard import held_locks
from cw.bindings_block import reads_through_gh
from cw.config import load_effective_clients
from cw.context_queue_metadata import build_queue_metadata
from cw.dev_queue import dev_queue_lock, load_dev_queue
from cw.dispatch import claimed_comments as claims_module
from cw.dispatch import dispatch_tick
from cw.dispatch.claimed_comments import (
    CLAIM_SWEEP_BUDGET_SECONDS,
    resolve_ticket_claims,
    sweep_claimed_comments,
)
from cw.gh import AGENT_COMMENT_MARKER
from cw.models import OrchestratorEventType, QueueItemStatus
from cw.models.bindings import Bindings
from cw.native_daemon import FakeNativeDaemonClient
from cw.posted_comments import claim_hold, claimed_ids
from cw.ticket_snapshot import (
    Purpose,
    SnapshotContext,
    bound_comments,
    context_for_client,
    record_snapshot,
)
from cw.tracker import TRACKER_GITHUB_ISSUES
from tests._clients_yaml import write_clients_yaml
from tests._doctor_helpers import make_client
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.plan_approval_builders import token_comment
from tests._shared.session_seeding import _make_ticket_task
from tests._shared.ticket_context import (
    issue_envelope_json,
    make_comment,
    make_snapshot_from,
)
from tests._ticket_view_helpers import events_of, seed_queue
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, OrchestratorConfig, TicketTask

_CLIENT = "client-a"
_NODE = "IC_kwDORXDxKc8AAAAB5JTa6A"
_BASE = "https://github.com/OWNER/REPO/issues/7"
_URL = f"{_BASE}#issuecomment-900"
_API_URL = "https://api.github.com/repos/OWNER/REPO/issues/comments/900"


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGhCli:
    return FakeGhCli().install(monkeypatch)


@pytest.fixture
def clients(tmp_path: Path) -> dict[str, ClientConfig]:
    return _register(tmp_path, bindings_github_cli())


def _register(root: Path, bindings: Bindings) -> dict[str, ClientConfig]:
    client = make_client(name=_CLIENT, workspace_path=root, bindings=bindings)
    write_clients_yaml(client)
    return load_effective_clients()


def _claim(comment_id: str, **fields: object) -> dict[str, object]:
    return {"comment_id": comment_id, "session_id": "s-0", "stage": "plan", **fields}


def _row(*claims: str, ticket_id: str = "7", **fields: object) -> TicketTask:
    return _make_ticket_task(
        ticket_id=ticket_id,
        client=_CLIENT,
        posted_comments=[_claim(c) for c in claims],
        **fields,
    )


def _thread(gh: FakeGhCli, ticket_id: str = "7", *, body: str = "done") -> None:
    """The ticket has one comment: node id ``_NODE``, REST id 900."""
    envelope = json.loads(issue_envelope_json(((_NODE, body, "2026-11-01T00:00:00Z"),)))
    envelope["comments"][0]["url"] = _URL
    gh.reply(
        *("issue", "view", ticket_id, "--json", "comments"),
        stdout=json.dumps({"comments": envelope["comments"]}),
    )


def _looked_up(gh: FakeGhCli) -> list[str]:
    return [record.argv[3] for record in gh.records]


# --- conversion ---


@pytest.mark.parametrize("reported", [_URL, "900", _API_URL, _NODE])
def test_url_numeric_and_api_url_convert_to_node_id(
    gh: FakeGhCli, clients: dict[str, ClientConfig], reported: str
) -> None:
    _thread(gh)
    seed_queue([_row(reported), _row(status=QueueItemStatus.FAILED)])

    sweep_claimed_comments(clients)

    row, _ = load_dev_queue().tasks
    (claim,) = row.posted_comments
    assert (claim.comment_id, claim.looked_up, claim.no_match) == (_NODE, True, False)
    assert not claim_hold(row)
    sweep_claimed_comments(clients)
    assert _looked_up(gh) == ["7"]


def test_two_forms_of_one_comment_become_one_claim(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    _thread(gh)
    seed_queue([_row(_URL, "900")])
    sweep_claimed_comments(clients)
    (row,) = load_dev_queue().tasks
    assert [c.comment_id for c in row.posted_comments] == [_NODE]


def test_successful_lookup_without_match_releases_hold(
    gh: FakeGhCli, clients: dict[str, ClientConfig], caplog: pytest.LogCaptureFixture
) -> None:
    """Also: 90 is a prefix of 900, not a match."""
    _thread(gh)
    seed_queue([_row("90")])
    with caplog.at_level(logging.WARNING):
        sweep_claimed_comments(clients)
    (row,) = load_dev_queue().tasks
    (claim,) = row.posted_comments
    assert (claim.comment_id, claim.looked_up, claim.no_match) == ("90", True, True)
    assert not claim_hold(row)
    assert "hold released" in caplog.text


def test_fetch_failure_keeps_hold_and_retries(
    gh: FakeGhCli, clients: dict[str, ClientConfig], caplog: pytest.LogCaptureFixture
) -> None:
    seed_queue([_row(_URL)])
    with caplog.at_level(logging.WARNING):
        sweep_claimed_comments(clients)
    (row,) = load_dev_queue().tasks
    (claim,) = row.posted_comments
    assert claim_hold(row)
    assert claim.looked_up is False
    assert claim.last_attempt_at is not None
    assert "claimed comment lookup failed" in caplog.text

    _thread(gh)
    sweep_claimed_comments(clients)
    (row,) = load_dev_queue().tasks
    assert claimed_ids(row) == {_NODE}


def test_an_unmarked_match_records_one_event(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    _thread(gh)
    seed_queue([_row(_URL)])
    sweep_claimed_comments(clients)
    (event,) = events_of(OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED)
    assert event.payload["comment_id"] == _NODE


def test_a_marked_match_records_none(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    _thread(gh, body=f"done\n\n{AGENT_COMMENT_MARKER}")
    seed_queue([_row(_URL)])
    sweep_claimed_comments(clients)
    assert events_of(OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED) == []


# --- one ticket, at result time ---


def test_one_ticket_is_settled_and_others_are_left(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    _thread(gh)
    seed_queue([_row(_URL), _row("900", ticket_id="8")])
    resolve_ticket_claims(_CLIENT, "7")
    mine, other = load_dev_queue().tasks
    assert claimed_ids(mine) == {_NODE}
    assert claim_hold(other)
    assert _looked_up(gh) == ["7"]


def test_a_ticket_without_pending_claims_runs_no_gh(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    seed_queue([_row()])
    resolve_ticket_claims(_CLIENT, "7")
    assert gh.records == []


# --- failures never escape ---


def _raise(*_args: object, **_kwargs: object) -> None:
    msg = "disk detail"
    raise OSError(msg)


@pytest.mark.parametrize("name", ["load_dev_queue", "save_dev_queue"])
def test_a_queue_failure_is_logged_and_the_hold_stands(
    gh: FakeGhCli,
    clients: dict[str, ClientConfig],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
) -> None:
    _thread(gh)
    seed_queue([_row(_URL)])
    with monkeypatch.context() as patched, caplog.at_level(logging.WARNING):
        patched.setattr(claims_module, name, _raise)
        resolve_ticket_claims(_CLIENT, "7")
        sweep_claimed_comments(clients)
    (row,) = load_dev_queue().tasks
    assert claim_hold(row)
    warned = [r.getMessage() for r in caplog.records if "OSError" in r.getMessage()]
    assert len(warned) == 2
    assert "disk detail" not in caplog.text


# --- budget and fairness ---


def test_sweep_stops_at_budget(
    gh: FakeGhCli, clients: dict[str, ClientConfig], caplog: pytest.LogCaptureFixture
) -> None:
    """Checked before each call: one slow lookup ends the sweep."""
    seed_queue([_row("900", ticket_id=str(n)) for n in range(3)])
    ticks = iter([0.0, 0.0, CLAIM_SWEEP_BUDGET_SECONDS, CLAIM_SWEEP_BUDGET_SECONDS])
    with caplog.at_level(logging.INFO, logger="cw.dispatch"):
        sweep_claimed_comments(clients, clock=lambda: next(ticks))
    assert _looked_up(gh) == ["0"]
    assert "2 ticket(s) deferred" in caplog.text
    assert all(claim_hold(row) for row in load_dev_queue().tasks)


def test_failing_rows_do_not_starve_new_ones(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    attempted = datetime(2026, 11, 1, tzinfo=UTC)
    rows = [_row("900", ticket_id=ticket) for ticket in ("recent", "older", "new")]
    rows[0].posted_comments[0].last_attempt_at = attempted + timedelta(hours=1)
    rows[1].posted_comments[0].last_attempt_at = attempted
    seed_queue(rows)
    sweep_claimed_comments(clients)
    assert _looked_up(gh) == ["new", "older", "recent"]


def test_an_unknown_client_is_skipped(gh: FakeGhCli) -> None:
    seed_queue([_row(_URL)])
    sweep_claimed_comments({})
    resolve_ticket_claims(_CLIENT, "7")
    assert gh.records == []


# --- locks ---


def test_no_lock_held_during_gh(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    with dev_queue_lock():
        assert held_locks() != ()
    _thread(gh)
    seed_queue([_row(_URL), _row("900", ticket_id="8")])
    resolve_ticket_claims(_CLIENT, "7")
    sweep_claimed_comments(clients)
    assert len(gh.records) == 2
    assert gh.lock_snapshots == [(), ()]


# --- other trackers ---


def _record_linear(comment_id: str) -> None:
    record_snapshot(
        make_snapshot_from([make_comment(comment_id)], ticket_id="7", client=_CLIENT)
    )


def test_non_github_uses_stored_snapshot(tmp_path: Path, gh: FakeGhCli) -> None:
    clients = _register(tmp_path, bindings_linear_mcp())
    seed_queue([_row()])
    _record_linear("lin-1")
    store = load_dev_queue()
    store.tasks[0].posted_comments = _row("lin-1", "lin-2").posted_comments
    seed_queue(store.tasks)

    sweep_claimed_comments(clients)

    assert gh.records == []
    (row,) = load_dev_queue().tasks
    assert [(c.comment_id, c.looked_up, c.no_match) for c in row.posted_comments] == [
        ("lin-1", True, False),
        ("lin-2", True, False),
    ]
    (event,) = events_of(OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED)
    assert event.payload["comment_id"] == "lin-1"


def test_url_claim_off_github_warns_and_holds_nothing(
    tmp_path: Path, gh: FakeGhCli, caplog: pytest.LogCaptureFixture
) -> None:
    clients = _register(tmp_path, bindings_linear_mcp())
    url = "https://linear.app/acme/issue/T-7#comment-1"
    seed_queue([_row(url)])
    with caplog.at_level(logging.WARNING):
        sweep_claimed_comments(clients)
    assert "cannot convert" in caplog.text
    assert gh.records == []
    (row,) = load_dev_queue().tasks
    rows = bound_comments(
        make_snapshot_from([make_comment("lin-1", author_id="op")]),
        SnapshotContext(github=False, operator_ids=("op",)),
        Purpose.APPROVAL_COMMENT,
        claimed_ids=claimed_ids(row),
        claim_hold=claim_hold(row),
    )
    assert [r["id"] for r in rows] == ["lin-1"]


def test_an_unreadable_stored_snapshot_settles_the_claims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clients = _register(tmp_path, bindings_linear_mcp())
    seed_queue([_row("lin-1")])
    monkeypatch.setattr(claims_module, "read", _raise)
    with caplog.at_level(logging.WARNING):
        sweep_claimed_comments(clients)
    assert "stored snapshot unreadable" in caplog.text
    (row,) = load_dev_queue().tasks
    assert row.posted_comments[0].looked_up is True


# --- the lookup and the hold readers agree on the tracker ---


def test_linear_binding_on_a_github_project_is_never_left_held(
    tmp_path: Path, gh: FakeGhCli
) -> None:
    clients = _register(tmp_path, bindings_linear_mcp())
    _write_tracker_config(tmp_path, TRACKER_GITHUB_ISSUES)
    seed_queue([_row(_URL)])
    ctx = context_for_client(clients[_CLIENT], tmp_path, resolve_login=False)
    assert (ctx.github, ctx.applies_claim_hold) == (True, False)

    sweep_claimed_comments(clients)

    assert gh.records == []
    (row,) = load_dev_queue().tasks
    assert not claim_hold(row)
    assert "posted_comment_hold" not in build_queue_metadata(row)


def test_unset_tracker_holds_for_readers_while_the_lookup_fails(
    tmp_path: Path, gh: FakeGhCli
) -> None:
    clients = _register(tmp_path, Bindings())
    seed_queue([_row(_URL)])

    sweep_claimed_comments(clients)

    assert _looked_up(gh) == ["7"]
    (row,) = load_dev_queue().tasks
    assert claim_hold(row)
    client = clients[_CLIENT]
    assert reads_through_gh(client)
    ctx = context_for_client(client, tmp_path, resolve_login=False)
    assert (ctx.github, ctx.applies_claim_hold) == (False, True)
    assert (
        bound_comments(
            make_snapshot_from([token_comment(_NODE, author="op")]),
            replace(ctx, operator_ids=("op",)),
            Purpose.APPROVAL_COMMENT,
            claimed_ids=claimed_ids(row),
            claim_hold=claim_hold(row),
        )
        == []
    )


# --- a failed lookup, then a spawn ---


def test_failed_lookup_then_spawn_still_denies(
    gh: FakeGhCli,
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
) -> None:
    """gh is down for the whole tick; the worker still learns of the hold."""
    write_clients_yaml(sample_client_config)
    seed_queue(
        [
            _make_ticket_task(
                ticket_id="7",
                client=sample_client_config.name,
                posted_comments=[_claim(_URL)],
            )
        ]
    )

    result = dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

    assert result.spawned == 1
    (row,) = load_dev_queue().tasks
    assert row.status == QueueItemStatus.RUNNING
    assert row.posted_comments[0].last_attempt_at is not None
    (context_path,) = _context_files(sample_client_config)
    metadata = json.loads(context_path.read_text())["queue_metadata"]
    assert metadata["posted_comment_hold"] is True
    assert metadata["posted_comment_ids"] == [_URL]
    assert build_queue_metadata(row)["posted_comment_hold"] is True
    token = token_comment(_NODE, author="op")
    assert (
        bound_comments(
            make_snapshot_from([token]),
            SnapshotContext(github=True, operator_login="op"),
            Purpose.APPROVAL_COMMENT,
            claimed_ids=claimed_ids(row),
            claim_hold=claim_hold(row),
        )
        == []
    )


def _context_files(client: ClientConfig) -> list[Path]:
    from cw.worktree import worktree_path_for

    path = worktree_path_for(client, f"{client.feature_branch_prefix}/7")
    return [path / ".claude" / "cw-context.json"]


def test_a_comment_without_an_id_is_no_match(
    gh: FakeGhCli, clients: dict[str, ClientConfig]
) -> None:
    comment = {"id": "", "url": _URL, "body": "done"}
    gh.reply(
        *("issue", "view", "7", "--json", "comments"),
        stdout=json.dumps({"comments": [comment]}),
    )
    seed_queue([_row(_URL)])
    sweep_claimed_comments(clients)
    (row,) = load_dev_queue().tasks
    assert claimed_ids(row) == {_URL}
    assert row.posted_comments[0].no_match is True


def test_the_budget_does_not_defer_a_stored_snapshot_read(tmp_path: Path) -> None:
    clients = _register(tmp_path, bindings_linear_mcp())
    seed_queue([_row("lin-1")])
    ticks = iter([0.0, CLAIM_SWEEP_BUDGET_SECONDS])
    sweep_claimed_comments(clients, clock=lambda: next(ticks))
    (row,) = load_dev_queue().tasks
    assert row.posted_comments[0].looked_up is True
