"""``cw ticket snapshot`` CLI: path selection, exit codes, render (RFC 0019 T1)."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import ticket as cli_ticket
from cw.cli._base import main
from cw.config import state_dir
from cw.exceptions import LockTimeoutError
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import OrchestratorEventType
from cw.models.posted_comment import ClaimedComment
from cw.ticket_snapshot import (
    MAX_COMMENTS,
    PreviousSnapshot,
    SnapshotRecord,
    StdinDocument,
    _fetch,
    _pending,
    _record,
    append_pending,
    list_pending,
    read,
    record_snapshot,
)
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.ticket_client_fixtures import bind_operators
from tests._shared.ticket_context import (
    issue_api_args,
    issue_object_json,
    observed_issue_envelope,
)
from tests._ticket_view_helpers import (
    ACME,
    events_of,
    make_task,
    queue_row,
    seed_queue,
)
from tests._tool_fakes import FakeGhCli

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

GH_TICKET = "7"
_ = main  # the root group must be imported so ``ticket`` resolves lazily


def _invoke(*args: str, stdin: str | None = None) -> Any:
    return CliRunner().invoke(main, ["ticket", "snapshot", *args], input=stdin)


#: The one comment that binds: any commenter off GitHub, the repo's own on it.
_RESOLUTIONS_COMMENT = f"a comment\n{RESOLUTIONS_MARKER}"


def _stdin_doc(author_id: str = "u1") -> str:
    return json.dumps(
        {
            "ticket_url": None,
            "title": "Linear ticket",
            "body": "body text",
            "comments": [
                {
                    "id": "c1",
                    "author_id": author_id,
                    "author": "someone",
                    "created_at": "2026-01-01T00:00:00Z",
                    "body": _RESOLUTIONS_COMMENT,
                    "minimized": False,
                }
            ],
        }
    )


def test_github_happy_path_json_row_updated_and_renders(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", lambda *_a, **_k: observed_issue_envelope()
    )
    result = _invoke(GH_TICKET, "-c", ACME, "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["row_updated"] is True
    assert payload["client"] == ACME
    assert queue_row(GH_TICKET).snapshot_digest == payload["snapshot_digest"]
    rendered = json.loads(
        (worktree / ".cw" / "context.json").read_text(encoding="utf-8")
    )
    assert rendered["ticket_id"] == GH_TICKET
    assert rendered["snapshot_digest"] == payload["snapshot_digest"]


def test_github_renders_session_from_cw_context(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (worktree / ".claude").mkdir()
    (worktree / ".claude" / "cw-context.json").write_text(
        json.dumps({"client": ACME, "session_id": "sess-42"}), encoding="utf-8"
    )
    seed_queue([make_task(ticket_id=GH_TICKET)])
    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", lambda *_a, **_k: observed_issue_envelope()
    )
    result = _invoke(GH_TICKET, "--json")
    assert result.exit_code == 0, result.output
    rendered = json.loads(
        (worktree / ".cw" / "context.json").read_text(encoding="utf-8")
    )
    assert rendered["materialized_by_session"] == "sess-42"


def test_no_row_exit_0_row_updated_false(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", lambda *_a, **_k: observed_issue_envelope()
    )
    result = _invoke(GH_TICKET, "-c", ACME, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["row_updated"] is False


def test_github_refuses_from_json_exit_1(github_client: Path, worktree: Path) -> None:
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=_stdin_doc())
    assert result.exit_code == 1
    assert "--from-json is refused" in result.output


def test_github_ticket_must_be_issue_number_exit_2(
    github_client: Path, worktree: Path
) -> None:
    result = _invoke("https://github.com/x/y/issues/1", "-c", ACME)
    assert result.exit_code == 2


def test_hash_prefixed_issue_number_accepted(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", lambda *_a, **_k: observed_issue_envelope()
    )
    result = _invoke("#7", "-c", ACME, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["ticket_id"] == "7"


def test_fetch_failure_exit_1(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_fetch, "fetch_issue_snapshot", lambda *_a, **_k: None)
    result = _invoke(GH_TICKET, "-c", ACME)
    assert result.exit_code == 1


def test_non_github_without_from_json_exit_1(
    linear_client: Path, worktree: Path
) -> None:
    result = _invoke(GH_TICKET, "-c", ACME)
    assert result.exit_code == 1


def test_non_github_from_json_stdin_happy(linear_client: Path, worktree: Path) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    result = _invoke(
        GH_TICKET, "-c", ACME, "--from-json", "-", "--json", stdin=_stdin_doc()
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["comments"] == 1
    assert queue_row(GH_TICKET).snapshot_digest == payload["snapshot_digest"]


def test_stdin_refusal_exit_1(linear_client: Path, worktree: Path) -> None:
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin="{bad")
    assert result.exit_code == 1


def test_from_json_other_than_dash_is_usage_error_exit_2(
    linear_client: Path, worktree: Path
) -> None:
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "file.json")
    assert result.exit_code == 2


def test_missing_client_exit_2(worktree: Path) -> None:
    result = _invoke(GH_TICKET)
    assert result.exit_code == 2


def test_unknown_client_exit_2(github_client: Path, worktree: Path) -> None:
    result = _invoke(GH_TICKET, "-c", "no-such-client")
    assert result.exit_code == 2


def test_client_falls_back_to_cw_context(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (worktree / ".claude").mkdir()
    (worktree / ".claude" / "cw-context.json").write_text(
        json.dumps({"client": ACME}), encoding="utf-8"
    )
    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", lambda *_a, **_k: observed_issue_envelope()
    )
    result = _invoke(GH_TICKET, "--json")
    assert result.exit_code == 0, result.output


# --- RFC 0019 T2 (#3712): author-conflict pass-through ---


@pytest.fixture
def record_calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Spy on ``cw.cli.ticket.record_snapshot``; delegates to the real one."""
    calls: list[dict[str, Any]] = []
    real = record_snapshot

    def _spy(snapshot: Any, **kwargs: Any) -> SnapshotRecord:
        calls.append(kwargs)
        return real(snapshot, **kwargs)

    monkeypatch.setattr(cli_ticket, "record_snapshot", _spy)
    return calls


def test_from_json_passes_detect_author_conflicts_and_flags_a_contradiction(
    linear_client: Path, worktree: Path, record_calls: list[dict[str, Any]]
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    first = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=_stdin_doc("u1"))
    assert first.exit_code == 0, first.output
    assert events_of(OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT) == []

    second = _invoke(
        GH_TICKET, "-c", ACME, "--from-json", "-", "--json", stdin=_stdin_doc("u2")
    )

    assert second.exit_code == 0, second.output
    assert [call["detect_author_conflicts"] for call in record_calls] == [True, True]
    stored = read(queue_row(GH_TICKET))
    assert stored is not None
    assert [c.author_conflict for c in stored.comments] == [True]
    (event,) = events_of(OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT)
    assert event.payload["comments"] == 1
    assert (
        event.payload["snapshot_digest"] == json.loads(second.output)["snapshot_digest"]
    )
    assert event.correlation_id == GH_TICKET


def test_github_path_never_detects_or_flags(
    github_client: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    record_calls: list[dict[str, Any]],
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    logins = iter(["first-login", "second-login"])

    def _envelope(*_a: object, **_k: object) -> dict[str, Any]:
        envelope = observed_issue_envelope()
        envelope["comments"][0]["author"] = {"login": next(logins)}
        return envelope

    monkeypatch.setattr(_fetch, "fetch_issue_snapshot", _envelope)
    for _ in range(2):
        result = _invoke(GH_TICKET, "-c", ACME, "--json")
        assert result.exit_code == 0, result.output

    assert [call["detect_author_conflicts"] for call in record_calls] == [False, False]
    stored = read(queue_row(GH_TICKET))
    assert stored is not None
    assert [c.author_conflict for c in stored.comments] == [False] * len(
        stored.comments
    )
    assert events_of(OrchestratorEventType.TICKET_SNAPSHOT_AUTHOR_CONFLICT) == []


# --- RFC 0028 H1 (#4599): the trust report ---

OPERATOR_ID = "u1"
NODE_ID = "IC_kwDORXDxKc8AAAAB5JTa6A"


@pytest.fixture
def operator_client(linear_client: Path) -> Path:
    """The Linear client whose operator is the author of :func:`_stdin_doc`."""
    bind_operators(linear_client, bindings_linear_mcp(operator_ids=[OPERATOR_ID]))
    return linear_client


def _comment(**overrides: object) -> dict[str, object]:
    return {
        "id": "c1",
        "author_id": OPERATOR_ID,
        "author": "someone",
        "created_at": "2026-01-01T00:00:00Z",
        "body": "a comment",
        **overrides,
    }


def _doc(*comments: dict[str, object]) -> str:
    return json.dumps({"title": "t", "body": "b", "comments": list(comments)})


def _report(*args: str, stdin: str | None = None) -> dict[str, Any]:
    source = [] if stdin is None else ["--from-json", "-"]
    result = _invoke(GH_TICKET, "-c", ACME, "--json", *source, *args, stdin=stdin)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    return payload


def _reason(payload: dict[str, Any]) -> str:
    """Why the one comment binds as the pre-flight resolutions, or does not."""
    (entry,) = payload["trust"]["comments"]
    assert entry["binding"] is (entry["reason"] == "bound")
    return str(entry["reason"])


def _github_envelope(monkeypatch: pytest.MonkeyPatch, *, comment_id: str) -> None:
    envelope = observed_issue_envelope()
    envelope["comments"] = [
        {
            **envelope["comments"][0],
            "id": comment_id,
            "author": {"login": OPERATOR_ID},
            "body": _RESOLUTIONS_COMMENT,
            "authorAssociation": "OWNER",
        }
    ]
    monkeypatch.setattr(_fetch, "fetch_issue_snapshot", lambda *_a, **_k: envelope)


def test_json_keys_and_types(operator_client: Path, worktree: Path) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    payload = _report(stdin=_doc(_comment(body="secret words", author="Ada Name")))
    assert {key: type(value) for key, value in payload.items()} == {
        "ticket_id": str,
        "client": str,
        "snapshot_digest": str,
        "snapshot_fetched_at": str,
        "previous_digest": type(None),
        "comments": int,
        "row_updated": bool,
        "context_path": str,
        "recorded": bool,
        "row_found": bool,
        "trust": dict,
    }
    assert (payload["recorded"], payload["row_found"]) == (True, True)
    assert payload["trust"] == {
        "body_resolutions_bind": True,
        "comments": [{"id": "c1", "binding": False, "reason": "not_resolutions"}],
    }
    text = json.dumps(payload)
    assert "secret words" not in text
    assert "Ada Name" not in text


def test_a_missing_row_is_known_and_not_unreadable(
    linear_client: Path, worktree: Path
) -> None:
    payload = _report(stdin=_stdin_doc())
    assert payload["row_found"] is False
    assert _reason(payload) == "bound"


def test_help_names_what_is_not_detected() -> None:
    text = " ".join(_invoke("--help").output.split())
    assert "it then never binds as resolutions" in text
    assert (
        "It reports which comment binds as the pre-flight resolutions, and why the"
        " others do not. It does not detect omitted comments, altered text or a"
        " misreported author id."
    ) in text


def test_plain_text_line_says_whether_it_was_recorded(
    linear_client: Path, worktree: Path
) -> None:
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=_stdin_doc())
    assert "recorded=True" in result.output


def _raise(error: BaseException) -> Callable[..., Any]:
    def _fail(*_args: object, **_kwargs: object) -> Any:
        raise error

    return _fail


def _lock_timeout() -> LockTimeoutError:
    return LockTimeoutError(
        "busy", lock_name="dev_queue", lock_path=state_dir() / "x", waited_s=1.0
    )


def _refuse_record(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """Make the record step fail the way *how* names."""
    if how == "store_write":
        monkeypatch.setattr(_record, "write_snapshot", _raise(OSError("read-only")))
    elif how == "lock_oserror":
        monkeypatch.setattr(_record, "dev_queue_lock", _raise(OSError("read-only")))
    elif how == "lock_timeout":
        monkeypatch.setattr(_record, "dev_queue_lock", _raise(_lock_timeout()))
    else:
        moved = PreviousSnapshot(row_found=True, readable=True, digest="0" * 64)
        monkeypatch.setattr(_record, "previous_snapshot_status", lambda *_a: moved)


REFUSALS = ["store_write", "lock_oserror", "lock_timeout", "row_moves"]


@pytest.mark.parametrize("pending", [False, True], ids=["alone", "after-pending"])
@pytest.mark.parametrize("how", REFUSALS)
def test_an_unrecorded_run_reports_the_same_trust_and_leaves_its_submission(
    operator_client: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    pending: bool,
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    document = _doc(_comment(), _comment(id="c2", author_id="stranger"))
    if pending:
        _leave_document(worktree, document)
    before = list_pending(worktree)
    with monkeypatch.context() as patch:
        _refuse_record(patch, how)
        payload = _report(stdin=document)

    assert payload["recorded"] is False
    assert payload["row_updated"] is False
    assert payload["row_found"] is True
    assert payload["previous_digest"] is None
    assert payload["comments"] == 2
    left = list_pending(worktree)
    assert len(left) == len(before) + 1
    assert set(before) <= set(left)
    rendered = json.loads((worktree / ".cw" / "context.json").read_text("utf-8"))
    assert rendered["snapshot_digest"] == payload["snapshot_digest"]
    assert queue_row(GH_TICKET).snapshot_digest is None

    recorded = _report(stdin=document)
    assert recorded["recorded"] is True
    assert recorded["trust"] == payload["trust"]
    assert list_pending(worktree) == []


def _leave_document(worktree: Path, document: str) -> None:
    append_pending(
        worktree,
        client=ACME,
        ticket_id=GH_TICKET,
        session_id=None,
        document=StdinDocument.model_validate_json(document),
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_a_read_only_state_directory_is_not_a_failure(
    operator_client: Path, worktree: Path
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    directory = state_dir()
    mode = directory.stat().st_mode
    directory.chmod(0o500)
    try:
        payload = _report(stdin=_stdin_doc())
    finally:
        directory.chmod(mode)
    assert payload["recorded"] is False
    assert _reason(payload) == "bound"


def test_an_unreadable_queue_leaves_the_comment_undetermined(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in (cli_ticket, _record):
        monkeypatch.setattr(module, "load_dev_queue", _raise(OSError("denied")))
    payload = _report(stdin=_stdin_doc())
    assert payload["recorded"] is False
    assert payload["row_found"] is None
    assert payload["previous_digest"] is None
    assert _reason(payload) == "undetermined"


def test_unreadable_claims_withhold_binding_of_a_recorded_run(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_ticket, "load_dev_queue", _raise(OSError("denied")))
    payload = _report(stdin=_stdin_doc())
    assert payload["recorded"] is True
    assert _reason(payload) == "undetermined"


def test_a_row_that_became_unreadable_during_the_run_withholds_binding(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = iter(
        [
            PreviousSnapshot(row_found=False, readable=True),
            PreviousSnapshot(row_found=True, readable=False),
        ]
    )
    monkeypatch.setattr(
        cli_ticket, "previous_snapshot_status", lambda *_a: next(states)
    )
    _refuse_record(monkeypatch, "store_write")
    assert _reason(_report(stdin=_stdin_doc())) == "undetermined"


def test_two_unrecorded_runs_still_see_the_author_conflict(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_record(monkeypatch, "store_write")
    _report(stdin=_stdin_doc("u2"))
    # The contradicted id is absent from the run in between.
    _report(stdin=_doc())
    payload = _report(stdin=_stdin_doc(OPERATOR_ID))
    assert _reason(payload) == "author_conflict"


def test_an_unrecorded_run_sees_a_conflict_with_the_row(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    first = _report(stdin=_stdin_doc("u2"))
    _refuse_record(monkeypatch, "store_write")
    payload = _report(stdin=_stdin_doc(OPERATOR_ID))
    assert _reason(payload) == "author_conflict"
    assert payload["previous_digest"] == first["snapshot_digest"]


def test_one_unrecorded_document_contradicting_itself_is_flagged(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_record(monkeypatch, "store_write")
    marked = {"body": _RESOLUTIONS_COMMENT}
    payload = _report(
        stdin=_doc(_comment(**marked), _comment(author_id="u2", **marked))
    )
    reasons = [entry["reason"] for entry in payload["trust"]["comments"]]
    assert reasons == ["author_conflict", "author_conflict"]


def test_a_refused_pending_document_is_kept_and_does_not_stop_the_run(
    operator_client: Path, worktree: Path
) -> None:
    seed_queue([make_task(ticket_id=GH_TICKET)])
    too_many = [_comment(id=f"c{i}") for i in range(MAX_COMMENTS + 1)]
    _leave_document(worktree, _doc(*too_many))
    payload = _report(stdin=_stdin_doc())
    assert payload["recorded"] is True
    (left,) = list_pending(worktree)
    assert left.endswith(".retry.json")


@pytest.mark.parametrize(
    "stdin",
    [
        "{bad",
        "[" * 200_000,
        _doc(*(_comment(id=f"c{i}") for i in range(MAX_COMMENTS + 1))),
    ],
    ids=["invalid", "nested", "cap"],
)
def test_refused_input_writes_nothing(
    linear_client: Path, worktree: Path, stdin: str
) -> None:
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=stdin)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert not (worktree / ".cw").exists()


def test_a_document_over_a_cap_is_never_left_for_later(
    linear_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_record(monkeypatch, "store_write")
    over = _doc(*(_comment(id=f"c{i}") for i in range(MAX_COMMENTS + 1)))
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=over)
    assert result.exit_code == 1
    assert not (worktree / ".cw").exists()


def test_a_submission_that_cannot_be_left_fails_the_run(
    linear_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_record(monkeypatch, "store_write")
    (worktree / ".cw").write_text("not a directory", encoding="utf-8")
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=_stdin_doc())
    assert result.exit_code == 1
    assert "could not leave the ticket submission" in result.output


def test_a_context_file_that_cannot_be_written_fails_the_run(
    linear_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_ticket, "write_context_json", _raise(OSError("full")))
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=_stdin_doc())
    assert result.exit_code == 1
    assert "could not write .cw/context.json" in result.output


@pytest.mark.parametrize("in_session", [False, True])
def test_an_unrecorded_run_says_when_no_hook_will_record_it(
    linear_client: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_session: bool,
) -> None:
    if in_session:
        (worktree / ".claude").mkdir()
        (worktree / ".claude" / "cw-context.json").write_text(
            json.dumps({"client": ACME, "session_id": "sess-42"}), encoding="utf-8"
        )
    _refuse_record(monkeypatch, "store_write")
    result = _invoke(GH_TICKET, "-c", ACME, "--from-json", "-", stdin=_stdin_doc())
    assert result.exit_code == 0
    assert ("no hook will record" in result.stderr) is not in_session


# --- --posted-id and the row's own claims ---


def test_posted_id_stops_that_comment_from_binding(
    operator_client: Path, worktree: Path
) -> None:
    payload = _report("--posted-id", "c1", "--posted-id", " ", stdin=_stdin_doc())
    assert _reason(payload) == "claimed"


def test_posted_id_never_makes_a_comment_bind(
    linear_client: Path, worktree: Path
) -> None:
    payload = _report("--posted-id", "c1", stdin=_doc(_comment()))
    assert _reason(payload) == "not_resolutions"


def test_a_non_node_posted_id_holds_every_comment_on_github(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_operators(github_client, bindings_github_cli(operator_ids=[OPERATOR_ID]))
    _github_envelope(monkeypatch, comment_id=NODE_ID)
    assert _reason(_report()) == "bound"
    assert _reason(_report("--posted-id", "IC_other")) == "bound"
    url = "https://github.com/o/r/issues/7#issuecomment-1"
    assert _reason(_report("--posted-id", url)) == "claim_held"


def test_an_unrelated_posted_id_does_not_hold_off_github(
    operator_client: Path, worktree: Path
) -> None:
    payload = _report("--posted-id", "c9", stdin=_stdin_doc())
    assert _reason(payload) == "bound"


def test_claims_on_any_row_of_the_ticket_count(
    operator_client: Path, worktree: Path
) -> None:
    older = make_task(ticket_id=GH_TICKET)
    older.posted_comments = [
        ClaimedComment(comment_id="c1", session_id="s", stage=older.stage)
    ]
    seed_queue([older, make_task(ticket_id=GH_TICKET)])
    assert _reason(_report(stdin=_stdin_doc())) == "claimed"


def test_an_unresolved_claim_on_the_row_holds_every_comment_on_github(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_operators(github_client, bindings_github_cli(operator_ids=[OPERATOR_ID]))
    _github_envelope(monkeypatch, comment_id=NODE_ID)
    row = make_task(ticket_id=GH_TICKET)
    row.posted_comments = [
        ClaimedComment(comment_id="12345", session_id="s", stage=row.stage)
    ]
    seed_queue([row])
    assert _reason(_report()) == "claim_held"


def test_a_claim_stored_during_the_run_still_subtracts(
    operator_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = make_task(ticket_id=GH_TICKET)
    seed_queue([row])
    real = record_snapshot

    def _record_then_claim(snapshot: Any, **kwargs: Any) -> SnapshotRecord:
        record = real(snapshot, **kwargs)
        stored = queue_row(GH_TICKET)
        stored.posted_comments = [
            ClaimedComment(comment_id="c1", session_id="s", stage=stored.stage)
        ]
        seed_queue([stored])
        return record

    monkeypatch.setattr(cli_ticket, "record_snapshot", _record_then_claim)
    assert _reason(_report(stdin=_stdin_doc())) == "claimed"


# --- a GitHub client never reads what a session left ---


def test_github_ignores_a_forged_submission(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_operators(github_client, bindings_github_cli(operator_ids=[OPERATOR_ID]))
    _github_envelope(monkeypatch, comment_id=NODE_ID)
    seed_queue([make_task(ticket_id=GH_TICKET)])
    _leave_document(
        worktree,
        _doc(_comment(id="forged"), _comment(id=NODE_ID, author_id="someone-else")),
    )
    monkeypatch.setattr(_pending, "_open_submission", _raise(AssertionError("opened")))
    payload = _report()
    assert [e["id"] for e in payload["trust"]["comments"]] == [NODE_ID]
    assert _reason(payload) == "bound"
    stored = read(queue_row(GH_TICKET))
    assert stored is not None
    assert [(c.id, c.author_conflict) for c in stored.comments] == [(NODE_ID, False)]
    # The fetch superseded what was left before it.
    assert list_pending(worktree) == []


def test_github_leaves_a_marker_with_no_document(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _github_envelope(monkeypatch, comment_id=NODE_ID)
    _refuse_record(monkeypatch, "store_write")
    assert _report()["recorded"] is False
    (name,) = list_pending(worktree)
    stored = json.loads(
        (worktree / ".cw" / "ticket-submissions" / name).read_text("utf-8")
    )
    assert stored["document"] is None


def test_github_keeps_a_marker_left_during_the_fetch(
    github_client: Path, worktree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fetch_while_another_run_leaves_one(*_a: object, **_k: object) -> Any:
        append_pending(
            worktree, client=ACME, ticket_id=GH_TICKET, session_id=None, document=None
        )
        return observed_issue_envelope()

    monkeypatch.setattr(
        _fetch, "fetch_issue_snapshot", _fetch_while_another_run_leaves_one
    )
    assert _report()["recorded"] is True
    assert len(list_pending(worktree)) == 1


# --- the pre-flight resolutions comment and body (RFC 0028 C1a, #4653) ---

_MARKED_BODY = f"Do not add `new_lock.py`.\n{RESOLUTIONS_MARKER}"


def _marked_doc() -> str:
    comment = _comment(body=_MARKED_BODY)
    return json.dumps({"title": "t", "body": _MARKED_BODY, "comments": [comment]})


def test_an_unset_tracker_binds_no_resolutions_and_says_why(
    linear_client: Path, worktree: Path
) -> None:
    """The stdin document carries no association, and nothing says who may write."""
    bind_operators(linear_client, bindings_github_cli(operator_ids=[OPERATOR_ID]))
    (linear_client / ".claude" / "project-config.yaml").unlink()
    payload = _report(stdin=_marked_doc())
    assert _reason(payload) == "association_unknown"
    assert payload["trust"]["body_resolutions_bind"] is False


def test_a_declared_non_github_tracker_binds_any_commenter_and_the_body(
    linear_client: Path, worktree: Path
) -> None:
    payload = _report(stdin=_marked_doc())
    assert _reason(payload) == "bound"
    assert payload["trust"]["body_resolutions_bind"] is True


@pytest.mark.parametrize(
    ("association", "binds"), [("COLLABORATOR", True), ("NONE", False)]
)
def test_github_reports_the_issue_authors_association(
    github_client: Path,
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
    association: str,
    binds: bool,
) -> None:
    _github_envelope(monkeypatch, comment_id=NODE_ID)
    FakeGhCli().reply(
        *issue_api_args(GH_TICKET), stdout=issue_object_json(association)
    ).install(monkeypatch)
    assert _report()["trust"]["body_resolutions_bind"] is binds
