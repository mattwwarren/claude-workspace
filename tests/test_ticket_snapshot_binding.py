"""The one trust evaluator for snapshot comments: the R3 rows (RFC 0019 T2, #3712).

B3, B4, B7 and B8 (voids, settles, the approved plan) went with #4654: no comment
carries them.

B9 (the finalize-findings carve-out) is a docs rule evaluated by the model; its
pin lives in ``tests/test_finalize_findings_comment.py`` and
``tests/test_impl_guard_staleness_docs.py``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from cw.codex_fix_loop.constraints import RESOLUTIONS_MARKER, select_constraint_comment
from cw.gh import _PLAN_MARKER, agent_marked_body
from cw.models import ClientConfig
from cw.models.bindings import Bindings
from cw.ticket_snapshot import (
    DEFAULT_SNAPSHOT_CONTEXT,
    BindReason,
    Purpose,
    SnapshotContext,
    binding_reason,
    body_binds,
    body_reason,
    bound_comments,
    context_for_client,
    read_for_stage,
    unbound_resolutions,
)
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.outbox_builders import client_config
from tests._shared.ticket_context import make_comment, make_snapshot_from
from tests._ticket_view_helpers import make_task

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from cw.ticket_snapshot import SnapshotComment, TicketSnapshot

OPERATOR = "operator"
PLAN_BODY = f"{_PLAN_MARKER} -->\nthe approved plan\n"
RESOLUTIONS_BODY = f"{RESOLUTIONS_MARKER}\nDo not add `new_lock.py`.\n"
ALL_PURPOSES = tuple(Purpose)


def _snapshot(*comments: SnapshotComment) -> TicketSnapshot:
    return make_snapshot_from(comments)


def _mcp(*operator_ids: str) -> SnapshotContext:
    """A declared non-GitHub client, as ``context_for_client`` builds one."""
    return SnapshotContext(operator_ids=tuple(operator_ids), holds_claims=False)


def _github(*operator_ids: str) -> SnapshotContext:
    return SnapshotContext(operator_ids=tuple(operator_ids), github=True)


def _bound(
    snapshot: TicketSnapshot | None,
    ctx: SnapshotContext,
    purpose: Purpose,
    *,
    claimed: Collection[str] = (),
    hold: bool = False,
) -> list[dict[str, object]]:
    """``bound_comments`` with no reported comment unless the test names one."""
    return bound_comments(
        snapshot,
        ctx,
        purpose,
        claimed_ids=frozenset(claimed),
        claim_hold=hold,
    )


def _ids(rows: Sequence[dict[str, object]]) -> list[object]:
    return [row["id"] for row in rows]


# --- B1: operator text, GitHub ---


def test_no_purpose_reads_a_plan_or_an_approval() -> None:
    """#4654: a comment can be text, a prohibition or the resolutions, only."""
    assert set(ALL_PURPOSES) == {
        Purpose.OPERATOR_TEXT,
        Purpose.CONSTRAINTS,
        Purpose.PREFLIGHT_RESOLUTIONS,
    }


def test_operator_text_github_any_author_ignores_operator_ids() -> None:
    snapshot = _snapshot(
        make_comment("op", author_id=OPERATOR),
        make_comment("other", author_id="stranger"),
        make_comment("anon", author_id=None, author=None),
        make_comment("agent", agent_authored=True),
        make_comment("empty", body=""),
        make_comment("blank", body="  \n\t "),
    )
    # operator_ids is non-empty and matches nobody; GitHub ignores it entirely.
    for ctx in (_github(), _github("someone-else")):
        rows = _bound(snapshot, ctx, Purpose.OPERATOR_TEXT)
        assert _ids(rows) == ["op", "other", "anon"]


# --- B2: operator text, MCP ---


def test_operator_text_mcp_binds_only_operator_ids() -> None:
    snapshot = _snapshot(
        make_comment("exact", author_id="U-1"),
        make_comment("folded", author_id="u-1"),
        make_comment("stranger", author_id="U-2"),
        make_comment("agent", author_id="U-1", agent_authored=True),
        make_comment("empty", author_id="U-1", body=""),
        make_comment("blank", author_id="U-1", body="  \n"),
    )
    rows = _bound(snapshot, _mcp("U-1"), Purpose.OPERATOR_TEXT)
    assert _ids(rows) == ["exact", "folded"]


def test_operator_ids_are_casefolded_at_evaluation_not_only_the_comment() -> None:
    snapshot = _snapshot(make_comment("c", author_id="u-1"))
    rows = _bound(snapshot, _mcp("U-1"), Purpose.OPERATOR_TEXT)
    assert _ids(rows) == ["c"]


# --- B5/B6: constraints ---


_RESOLUTION_PURPOSES = (Purpose.CONSTRAINTS, Purpose.PREFLIGHT_RESOLUTIONS)
_UNTRUSTED = ("NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "owner", "")


def _marked(comment_id: str = "c", **kwargs: Any) -> SnapshotComment:
    return make_comment(comment_id, **{"body": RESOLUTIONS_BODY, **kwargs})


def _unset(*operator_ids: str) -> SnapshotContext:
    """A client with no declared tracker: read through gh, not the GitHub rules."""
    return SnapshotContext(operator_ids=tuple(operator_ids), holds_claims=True)


@pytest.mark.parametrize("purpose", _RESOLUTION_PURPOSES)
@pytest.mark.parametrize(
    ("comment", "github", "other"),
    [
        (_marked(author_association="OWNER"), "bound", "bound"),
        (_marked(author_association="MEMBER"), "bound", "bound"),
        (_marked(author_association="COLLABORATOR"), "bound", "bound"),
        *[
            (_marked(author_association=value), "author_untrusted", "bound")
            for value in _UNTRUSTED
        ],
        (_marked(author_association=None), "association_unknown", "bound"),
        (_marked(author_id=None, author=None), "bound", "bound"),
        (
            _marked(body=agent_marked_body(RESOLUTIONS_BODY), agent_authored=True),
            "agent_authored",
            "agent_authored",
        ),
        # A self-disclosing comment carries no marker line; cw sets the flag.
        (_marked(agent_authored=True), "agent_authored", "agent_authored"),
        (_marked(body="plain"), "not_resolutions", "not_resolutions"),
        (
            _marked(body=f"## Blocking Review Findings\n{RESOLUTIONS_BODY}"),
            "pipeline_written",
            "pipeline_written",
        ),
        (
            _marked(
                body="(part 1 of 2)\n\n## Pending Verification Scan\n"
                + RESOLUTIONS_BODY
            ),
            "pipeline_written",
            "pipeline_written",
        ),
        (
            _marked(body=PLAN_BODY + RESOLUTIONS_BODY),
            "pipeline_written",
            "pipeline_written",
        ),
        (
            _marked(body=f"<!-- plan-soundness-reviewed: x -->\n{RESOLUTIONS_BODY}"),
            "pipeline_written",
            "pipeline_written",
        ),
        (_marked(author_conflict=True), "author_conflict", "author_conflict"),
    ],
)
def test_who_may_write_the_resolutions_comment(
    purpose: Purpose, comment: SnapshotComment, github: str, other: str
) -> None:
    """One author rule for resolutions and constraints; ids and login do not count."""
    for ids in ((), (OPERATOR,), ("someone-else",)):
        for login in (None, OPERATOR):
            gh_ctx = replace(_github(*ids), operator_login=login)
            mcp_ctx = replace(_mcp(*ids), operator_login=login)
            assert _reason(comment, gh_ctx, purpose) == github
            assert _reason(comment, mcp_ctx, purpose) == other
            # A ticket read through gh needs the association whatever is declared.
            unset = replace(_unset(*ids), operator_login=login)
            assert _reason(comment, unset, purpose) == github


@pytest.mark.parametrize("ctx", [_github(), _unset()], ids=["gh", "unset"])
def test_claims_refuse_resolutions_and_never_constraints(ctx: SnapshotContext) -> None:
    comment = _marked()
    purpose = Purpose.PREFLIGHT_RESOLUTIONS
    assert _reason(comment, ctx, purpose, claimed=["c"]) is BindReason.CLAIMED
    assert _reason(comment, ctx, purpose, hold=True) is BindReason.CLAIM_HELD
    for claimed, hold in ((["c"], False), ([], True), (["c"], True)):
        reason = _reason(comment, ctx, Purpose.CONSTRAINTS, claimed=claimed, hold=hold)
        assert reason is BindReason.BOUND
    # Read without the row's claims, the same comment binds; the author rule stays.
    assert _reason(comment, ctx, purpose) is BindReason.BOUND
    for refused in (_marked(author_association="NONE"), _marked(agent_authored=True)):
        assert _reason(refused, ctx, purpose) is not BindReason.BOUND


def test_a_claimed_id_is_refused_off_github_and_the_hold_is_not_applied() -> None:
    purpose = Purpose.PREFLIGHT_RESOLUTIONS
    assert _reason(_marked(), _mcp(), purpose, claimed=["c"]) is BindReason.CLAIMED
    assert _reason(_marked(), _mcp(), purpose, hold=True) is BindReason.BOUND


def test_the_newest_qualifying_comment_is_the_last_in_snapshot_order() -> None:
    snapshot = _snapshot(
        # Earlier in snapshot order but with the lexically LARGER created_at.
        _marked("operator", created_at="2026-12-31T00:00:00Z"),
        _marked(
            "member",
            author_id="colleague",
            author_association="MEMBER",
            created_at="2026-01-01T00:00:00Z",
        ),
        _marked("stranger", author_id="x", author_association="NONE"),
    )
    rows = _bound(snapshot, _github(OPERATOR), Purpose.CONSTRAINTS)
    assert _ids(rows) == ["operator", "member"]
    chosen = select_constraint_comment(rows, ticket_text=None)
    assert chosen is not None
    assert chosen["id"] == "member"


@pytest.mark.parametrize(
    ("ctx", "association", "reason"),
    [
        (_github(), "OWNER", BindReason.BOUND),
        (_github(), "MEMBER", BindReason.BOUND),
        (_github(), "COLLABORATOR", BindReason.BOUND),
        (_github(), "CONTRIBUTOR", BindReason.AUTHOR_UNTRUSTED),
        (_github(), None, BindReason.ASSOCIATION_UNKNOWN),
        (_unset("operator"), "OWNER", BindReason.BOUND),
        (_unset("operator"), None, BindReason.ASSOCIATION_UNKNOWN),
        (_mcp(), None, BindReason.BOUND),
        (SnapshotContext(), "OWNER", BindReason.ASSOCIATION_UNKNOWN),
        (
            SnapshotContext(github=True, holds_claims=False),
            "NONE",
            BindReason.AUTHOR_UNTRUSTED,
        ),
    ],
)
def test_the_issue_body_follows_the_same_author_rule(
    ctx: SnapshotContext, association: str | None, reason: BindReason
) -> None:
    snapshot = make_snapshot_from([], author_association=association)
    assert body_reason(snapshot, ctx) is reason
    assert body_binds(snapshot, ctx) is (reason is BindReason.BOUND)


@pytest.mark.parametrize("ctx", [_github(), _unset(), SnapshotContext()])
def test_no_body_binds_without_a_snapshot_on_a_ticket_read_through_gh(
    ctx: SnapshotContext,
) -> None:
    assert body_reason(None, ctx) is BindReason.ASSOCIATION_UNKNOWN
    assert body_binds(None, ctx) is False


def test_a_declared_non_github_body_binds_without_a_snapshot() -> None:
    assert body_binds(None, _mcp()) is True


def test_unbound_resolutions_names_each_marker_comment_that_does_not_bind() -> None:
    snapshot = _snapshot(
        _marked("ok"),
        make_comment("plain"),
        _marked("stranger", author_association="NONE"),
        _marked("unknown", author_association=None),
        _marked("mine"),
        _marked("agent", agent_authored=True),
    )

    def _pairs(purpose: Purpose, *, hold: bool) -> list[tuple[str, str]]:
        unbound = unbound_resolutions(
            snapshot, _github(), purpose, claimed_ids=["mine"], claim_hold=hold
        )
        return [(comment.id, reason.value) for comment, reason in unbound]

    author = [("stranger", "author_untrusted"), ("unknown", "association_unknown")]
    assert _pairs(Purpose.CONSTRAINTS, hold=True) == [
        *author,
        ("agent", "agent_authored"),
    ]
    assert _pairs(Purpose.PREFLIGHT_RESOLUTIONS, hold=False) == [
        *author,
        ("mine", "claimed"),
        ("agent", "agent_authored"),
    ]
    assert _pairs(Purpose.PREFLIGHT_RESOLUTIONS, hold=True) == [
        ("ok", "claim_held"),
        *author,
        ("mine", "claim_held"),
        ("agent", "agent_authored"),
    ]


# --- B10/B11/B12 ---


@pytest.mark.parametrize("author_id", [None, "", "  "])
def test_null_or_blank_author_id_never_binds(author_id: str | None) -> None:
    snapshot = _snapshot(make_comment("c", author_id=author_id))
    # A blank id never matches even an operator_ids entry that is also blank-ish.
    assert _bound(snapshot, _mcp("U-1", " "), Purpose.OPERATOR_TEXT) == []


@pytest.mark.parametrize(
    "purpose", [p for p in ALL_PURPOSES if p not in _RESOLUTION_PURPOSES]
)
def test_empty_operator_ids_binds_nothing_on_mcp(purpose: Purpose) -> None:
    snapshot = _snapshot(
        make_comment("a", body=PLAN_BODY + RESOLUTIONS_BODY, author_id="U-1"),
        make_comment("b", body=PLAN_BODY + RESOLUTIONS_BODY, author_id="operator"),
    )
    assert _bound(snapshot, _mcp(), purpose) == []


@pytest.mark.parametrize("purpose", ALL_PURPOSES)
def test_author_conflict_is_untrusted_all_purposes(purpose: Purpose) -> None:
    # The resolutions rule refuses a plan of record, so it gets its own body.
    marked = purpose in _RESOLUTION_PURPOSES
    body = RESOLUTIONS_BODY if marked else PLAN_BODY
    snapshot = _snapshot(
        make_comment("flagged", body=body, author_id="U-1", author_conflict=True),
        make_comment("clean", body=body, author_id="U-1"),
    )
    rows = _bound(snapshot, _mcp("U-1"), purpose)
    assert _ids(rows) == ["clean"]


# --- the whole table at once: which ids bind, per rule set and claim state ---

_TABLE_CLAIMED = ("reported", "plan", "res-reported")


def _table_snapshot() -> TicketSnapshot:
    return _snapshot(
        make_comment("op"),
        make_comment("stranger", author_id="stranger"),
        make_comment("anon", author_id=None, author=None),
        make_comment("conflict", author_conflict=True),
        make_comment("agent", agent_authored=True),
        make_comment("blank", body=" \n"),
        make_comment("plan", body=PLAN_BODY),
        make_comment("reported"),
        make_comment("res", body=RESOLUTIONS_BODY, author_id="colleague"),
        make_comment("res-reported", body=RESOLUTIONS_BODY, author_id="colleague"),
        make_comment(
            "res-stranger",
            body=RESOLUTIONS_BODY,
            author_id="stranger",
            author_association="NONE",
        ),
    )


_RES = ["res", "res-reported"]
_ANY_RES = [*_RES, "res-stranger"]
_GITHUB_TEXT = ["op", "stranger", "anon", "conflict", "plan", "reported", *_ANY_RES]
_IDENTITY = ["op", "plan", "reported"]


@pytest.mark.parametrize(
    ("github", "purpose", "plain", "claimed", "held"),
    [
        (True, Purpose.OPERATOR_TEXT, _GITHUB_TEXT, _GITHUB_TEXT, _GITHUB_TEXT),
        (True, Purpose.CONSTRAINTS, _RES, _RES, _RES),
        (True, Purpose.PREFLIGHT_RESOLUTIONS, _RES, ["res"], []),
        (False, Purpose.OPERATOR_TEXT, _IDENTITY, _IDENTITY, _IDENTITY),
        (False, Purpose.CONSTRAINTS, _ANY_RES, _ANY_RES, _ANY_RES),
        (
            False,
            Purpose.PREFLIGHT_RESOLUTIONS,
            _ANY_RES,
            ["res", "res-stranger"],
            _ANY_RES,
        ),
    ],
)
def test_bound_ids_per_rule_set_purpose_and_claim_state(
    github: bool,
    purpose: Purpose,
    plain: list[str],
    claimed: list[str],
    held: list[str],
) -> None:
    ctx = _github(OPERATOR) if github else _mcp(OPERATOR)
    snapshot = _table_snapshot()
    assert _ids(_bound(snapshot, ctx, purpose)) == plain
    assert _ids(_bound(snapshot, ctx, purpose, claimed=_TABLE_CLAIMED)) == claimed
    assert _ids(_bound(snapshot, ctx, purpose, hold=True)) == held


# --- B13: legacy dict shape and casefold scope ---


def test_legacy_dict_shape_and_casefold_only_on_mcp() -> None:
    snapshot = _snapshot(
        make_comment(
            "c1",
            body="hello",
            author_id="User-ID",
            author="Display Name",
            created_at="2026-11-18T12:00:00Z",
        ),
        make_comment("c2", body="anon", author_id=None, author=None),
    )
    mcp_rows = _bound(snapshot, _mcp("user-id"), Purpose.OPERATOR_TEXT)
    assert mcp_rows == [
        {
            "id": "c1",
            "body": "hello",
            "author": {"login": "Display Name"},
            "createdAt": "2026-11-18T12:00:00Z",
        }
    ]
    github_rows = _bound(snapshot, _github(), Purpose.OPERATOR_TEXT)
    assert github_rows[1]["author"] is None
    assert github_rows[0]["author"] == {"login": "Display Name"}


def test_none_snapshot_binds_nothing() -> None:
    for purpose in ALL_PURPOSES:
        assert _bound(None, _github(), purpose) == []
        assert _bound(None, _mcp("U-1"), purpose) == []


# --- SnapshotContext defaults ---


def test_default_snapshot_context_is_fail_closed() -> None:
    ctx = DEFAULT_SNAPSHOT_CONTEXT
    assert ctx == SnapshotContext()
    assert ctx.github is False
    assert ctx.operator_ids == ()
    assert ctx.operator_login is None
    assert ctx.resolve is read_for_stage
    assert ctx.comments_readable is False
    # A marker comment and body both recorded as an owner's still bind nothing.
    snapshot = make_snapshot_from(
        [make_comment("c"), _marked("res")],
        body=RESOLUTIONS_BODY,
        author_association="OWNER",
    )
    for purpose in ALL_PURPOSES:
        assert _bound(snapshot, ctx, purpose) == []
    assert ctx.declared_non_github is False
    assert body_binds(snapshot, ctx) is False


@pytest.mark.parametrize(
    ("github", "ids", "readable"),
    [(False, (), False), (False, ("U",), True), (True, (), True), (True, ("U",), True)],
)
def test_comments_readable_follows_github_or_operator_ids(
    github: bool, ids: tuple[str, ...], readable: bool
) -> None:
    assert (
        SnapshotContext(operator_ids=ids, github=github).comments_readable is readable
    )


# --- context_for_client ---


def _client(tmp_path: Path, bindings: Bindings, tracker: str | None) -> ClientConfig:
    return client_config(tmp_path, bindings=bindings, tracker=tracker).model_copy(
        update={"operator_github_login": "configured-login"}
    )


def test_context_for_client_github_flag_comes_from_the_tracker_config(
    tmp_path: Path,
) -> None:
    gh = context_for_client(
        _client(tmp_path / "gh", bindings_github_cli(), "github-issues"),
        tmp_path,
        resolve_login=False,
    )
    other = context_for_client(
        _client(tmp_path / "linear", bindings_github_cli(), "linear"),
        tmp_path,
        resolve_login=False,
    )
    unset = context_for_client(
        _client(tmp_path / "unset", bindings_github_cli(), None),
        tmp_path,
        resolve_login=False,
    )
    assert gh.github is True
    assert other.github is False
    assert unset.github is False


@pytest.mark.parametrize(
    ("bindings", "tracker", "declared"),
    [
        (bindings_linear_mcp(), "linear", True),
        (Bindings(), "linear", True),
        (Bindings(), None, False),
        (Bindings(), "github-issues", False),
        (bindings_github_cli(), "linear", False),
    ],
)
def test_only_a_declared_other_tracker_is_declared_non_github(
    tmp_path: Path, bindings: Bindings, tracker: str | None, declared: bool
) -> None:
    client = _client(tmp_path, bindings, tracker)
    ctx = context_for_client(client, tmp_path, resolve_login=False)
    assert ctx.declared_non_github is declared


def test_context_for_client_takes_operator_ids_from_bindings(tmp_path: Path) -> None:
    client = _client(
        tmp_path, bindings_linear_mcp(operator_ids=["U-1", "u-2"]), "linear"
    )
    ctx = context_for_client(client, tmp_path, resolve_login=False)
    assert ctx.operator_ids == ("U-1", "u-2")
    assert ctx.comments_readable is True


def test_context_for_client_without_a_tickets_binding_has_no_ids(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path, Bindings(), None)
    ctx = context_for_client(client, tmp_path, resolve_login=False)
    assert ctx.operator_ids == ()
    assert ctx.comments_readable is False


def test_context_for_client_resolves_login_only_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, bindings_github_cli(), "github-issues")
    assert (
        context_for_client(client, tmp_path, resolve_login=True).operator_login
        == "configured-login"
    )
    calls: list[str] = []

    def _resolve(candidate: ClientConfig) -> str:
        calls.append(candidate.name)
        return "x"

    monkeypatch.setattr("cw.ticket_snapshot._binding.resolve_operator_login", _resolve)
    assert (
        context_for_client(client, tmp_path, resolve_login=False).operator_login is None
    )
    assert calls == []


def test_context_for_client_default_resolver_reads_without_refreshing(
    tmp_path: Path,
) -> None:
    client = _client(tmp_path, bindings_github_cli(), "github-issues")
    ctx = context_for_client(client, tmp_path, resolve_login=False)
    assert ctx.resolve is read_for_stage
    assert ctx.resolve(make_task(), "review") is None


def test_context_for_client_refresh_resolver_calls_snapshot_for_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, bindings_github_cli(), "github-issues")
    seen: list[tuple[object, object, object, str]] = []
    sentinel = _snapshot(make_comment("c"))

    def _fake(
        task: object,
        client_arg: object,
        worktree: object,
        *,
        stage: str,
        courier: object = None,
    ) -> TicketSnapshot:
        seen.append((task, client_arg, worktree, stage))
        return sentinel

    monkeypatch.setattr("cw.ticket_snapshot._binding.snapshot_for_stage", _fake)
    ctx = context_for_client(client, tmp_path, resolve_login=False, refresh=True)
    task = make_task()
    assert ctx.resolve is not read_for_stage
    assert ctx.resolve(task, "review") is sentinel
    assert seen == [(task, client, tmp_path, "review")]


def test_refresh_context_forwards_the_courier_to_snapshot_for_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, bindings_linear_mcp(), "linear")
    seen: list[object] = []
    sentinel = _snapshot(make_comment("c"))

    def _courier(_task: object, _client: object) -> TicketSnapshot:
        return sentinel

    def _fake(
        task: object,
        client_arg: object,
        worktree: object,
        *,
        stage: str,
        courier: object = None,
    ) -> TicketSnapshot:
        seen.append(courier)
        return sentinel

    monkeypatch.setattr("cw.ticket_snapshot._binding.snapshot_for_stage", _fake)
    ctx = context_for_client(
        client, tmp_path, resolve_login=False, refresh=True, courier=_courier
    )

    assert ctx.resolve(make_task(), "review") is sentinel
    assert seen == [_courier]


def test_a_non_refreshing_context_ignores_the_courier(tmp_path: Path) -> None:
    client = _client(tmp_path, bindings_linear_mcp(), "linear")
    calls: list[object] = []

    def _courier(task: object, _client: object) -> TicketSnapshot:
        calls.append(task)
        return _snapshot(make_comment("c"))

    ctx = context_for_client(
        client, tmp_path, resolve_login=False, refresh=False, courier=_courier
    )

    assert ctx.resolve is read_for_stage
    assert ctx.resolve(make_task(), "review") is None
    assert calls == []


# --- reported comments (#4598) ---

_CLAIMED = "IC_kwDORXDxKc8AAAAB5JTa6A"


@pytest.mark.parametrize("ctx", [_github(OPERATOR), _mcp(OPERATOR)], ids=["gh", "mcp"])
@pytest.mark.parametrize("purpose", ALL_PURPOSES)
def test_empty_claims_leave_every_purpose_unchanged(
    purpose: Purpose, ctx: SnapshotContext
) -> None:
    """A claim on another ticket's comment is no claim here either."""
    snapshot = _snapshot(
        make_comment("op"),
        make_comment("plan", body=PLAN_BODY),
        make_comment("res", body=RESOLUTIONS_BODY),
        make_comment("agent", agent_authored=True),
        make_comment("stranger", author_id="stranger"),
    )
    assert _bound(snapshot, ctx, purpose, claimed=["elsewhere"]) == _bound(
        snapshot, ctx, purpose
    )


@pytest.mark.parametrize("ctx", [_github(OPERATOR), _mcp(OPERATOR)], ids=["gh", "mcp"])
@pytest.mark.parametrize("purpose", [Purpose.OPERATOR_TEXT, Purpose.CONSTRAINTS])
def test_claimed_objection_and_constraint_still_bind(
    purpose: Purpose, ctx: SnapshotContext
) -> None:
    snapshot = _snapshot(make_comment(_CLAIMED, body=RESOLUTIONS_BODY))
    rows = _bound(snapshot, ctx, purpose, claimed=[_CLAIMED], hold=True)
    assert _ids(rows) == [_CLAIMED]


def test_hold_denies_the_resolutions_grant_github_only() -> None:
    snapshot = _snapshot(make_comment("res", body=RESOLUTIONS_BODY))
    purpose = Purpose.PREFLIGHT_RESOLUTIONS
    assert _bound(snapshot, _github(OPERATOR), purpose, hold=True) == []
    assert _ids(_bound(snapshot, _mcp(OPERATOR), purpose, hold=True)) == ["res"]


# --- why a comment binds or not (#4599) ---


def _reason(
    comment: SnapshotComment,
    ctx: SnapshotContext,
    purpose: Purpose,
    *,
    claimed: Collection[str] = (),
    hold: bool = False,
) -> BindReason:
    return binding_reason(
        comment,
        ctx,
        purpose,
        claimed_ids=frozenset(claimed),
        claim_hold=hold,
    )


_BOTH = [_github(OPERATOR), _mcp(OPERATOR)]


def test_identity_reasons_are_checked_in_a_fixed_order() -> None:
    purpose = Purpose.OPERATOR_TEXT
    conflicted = make_comment(author_id=None, author_conflict=True)
    assert _reason(conflicted, _mcp(), purpose) is BindReason.AUTHOR_CONFLICT
    missing = make_comment(author_id=" ")
    assert _reason(missing, _mcp(), purpose) is BindReason.AUTHOR_ID_MISSING
    named = make_comment(author_id="stranger", agent_authored=True)
    assert _reason(named, _mcp(), purpose) is BindReason.NO_OPERATOR_IDS
    assert _reason(named, _mcp(OPERATOR), purpose) is BindReason.AUTHOR_NOT_OPERATOR


@pytest.mark.parametrize("ctx", _BOTH, ids=["gh", "mcp"])
def test_text_reasons(ctx: SnapshotContext) -> None:
    purpose = Purpose.OPERATOR_TEXT
    agent = make_comment(body="", agent_authored=True)
    assert _reason(agent, ctx, purpose) is BindReason.AGENT_AUTHORED
    assert _reason(make_comment(body=" \n"), ctx, purpose) is BindReason.BODY_BLANK
    assert _reason(make_comment(), ctx, purpose) is BindReason.BOUND


@pytest.mark.parametrize("ctx", _BOTH, ids=["gh", "mcp"])
def test_claimed_reason_on_both_rule_sets(ctx: SnapshotContext) -> None:
    purpose = Purpose.PREFLIGHT_RESOLUTIONS
    assert _reason(_marked(_CLAIMED), ctx, purpose, claimed=[_CLAIMED]) is (
        BindReason.CLAIMED
    )
    # What the comment itself is comes first.
    agent = _marked(_CLAIMED, agent_authored=True)
    assert _reason(agent, ctx, purpose, claimed=[_CLAIMED], hold=True) is (
        BindReason.AGENT_AUTHORED
    )


def test_claim_held_reason_follows_the_hold_rule() -> None:
    purpose = Purpose.PREFLIGHT_RESOLUTIONS
    comment = _marked("op")
    held = _reason(comment, _github(OPERATOR), purpose, hold=True)
    assert held is BindReason.CLAIM_HELD
    assert _reason(comment, _mcp(OPERATOR), purpose, hold=True) is BindReason.BOUND
    # The hold is decided by how the client reads tickets, not by the rule set.
    ctx = SnapshotContext(operator_ids=(OPERATOR,), github=True, holds_claims=False)
    assert _reason(comment, ctx, purpose, hold=True) is BindReason.BOUND
